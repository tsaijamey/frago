#!/usr/bin/env python3
"""CLI entrypoint for idempotent observer-slots.json cleanup and backup restoration."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from frago.server.services.observer_slots_cleanup import run_cleanup, run_restore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotent cleanup and verified restore for stale observer-slots.json files.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without writing any session or backup files (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes atomically with backup/manifest (or execute restore).",
    )
    parser.add_argument(
        "--restore",
        action="store_true",
        help="Restore observer-slots.json files from an existing backup directory.",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Backup root directory (override default for --apply, required for --restore).",
    )
    parser.add_argument(
        "--session-dir",
        type=Path,
        default=None,
        help="Session base directory (overrides FRAGO_SESSION_DIR / ~/.frago/sessions).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional path to write JSON report.",
    )
    args = parser.parse_args(argv)

    apply_mode = bool(args.apply)
    if args.restore:
        if args.backup_dir is None:
            parser.error("--restore requires --backup-dir")
        result = run_restore(backup_dir=args.backup_dir, apply=apply_mode)
    else:
        result = run_cleanup(
            session_base_dir=args.session_dir,
            apply=apply_mode,
            backup_dir=args.backup_dir,
        )

    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
