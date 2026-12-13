"""CLI entry point."""

from __future__ import annotations

import argparse
import logging
import sys


def main() -> None:
    """Run the session-manager command line."""
    parser = argparse.ArgumentParser(description="Sway/i3 session manager")
    parser.add_argument(
        "action",
        choices=["save", "restore", "has-session", "diff"],
        help=(
            "session action ('has-session' exits 0 when restorable content "
            "exists, 'diff' shows live vs saved)"
        ),
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=False,
        help="suppress desktop notifications",
    )
    parser.add_argument(
        "--workspace",
        type=str,
        default=None,
        help="restore only this workspace (for example, --workspace 3)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="save an empty session over a populated state file",
    )
    args = parser.parse_args()
    if args.force and args.action != "save":
        parser.error("--force is only valid with save")

    logging.basicConfig(format="%(message)s", level=logging.INFO)
    quiet = args.quiet

    from .config import Settings

    settings = Settings.from_environment()

    try:
        if args.action == "save":
            from .save import SaveStatus, save_session

            status = save_session(
                notify_user=not quiet, force=args.force, settings=settings
            )
            if status is not SaveStatus.SAVED:
                # The status value is the exit code. A refused empty save
                # exits 3 so a power action can continue without a snapshot.
                raise SystemExit(int(status))
        elif args.action == "restore":
            from .restore import restore_session

            restore_session(
                notify_user=not quiet,
                workspace_filter=args.workspace,
                settings=settings,
            )
        elif args.action == "diff":
            from .restore import diff_sessions

            if not diff_sessions(settings=settings):
                raise SystemExit(1)
        else:
            from .restore import has_restorable_content

            raise SystemExit(0 if has_restorable_content(settings=settings) else 1)
    except OSError as exc:
        # The compositor is not reachable, or it stopped answering. Say so
        # plainly and exit non-zero instead of dumping a traceback on the
        # user. `IpcError` is an `OSError`, and so is `TimeoutError`.
        print(f"Cannot reach the window manager: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
