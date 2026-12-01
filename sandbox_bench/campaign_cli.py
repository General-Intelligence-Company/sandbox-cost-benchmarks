"""One command for provider selection, preparation, execution, and reporting."""

import argparse
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys

from .campaign_config import configurations, preflight, selected_providers


def main():
    parser = argparse.ArgumentParser(prog="sandbox-cost", description="Compare browser-task costs across sandbox providers")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "check"):
        command = sub.add_parser(name, help="Run paid provider tests" if name == "run" else "Check local credentials/configuration without provider calls")
        selection = command.add_mutually_exclusive_group(required=True)
        selection.add_argument("--all", action="store_true")
        selection.add_argument("--providers", help="Comma-separated providers: boat,tensorlake,beam,modal,blaxel,exe,vercel")
        command.add_argument("--runs", type=int, default=10,
                             help="Two-task runs per strategy (default: 10)")
        command.add_argument("--idle-seconds", type=float, default=60)
        command.add_argument("--modal-mode", choices=("both", "reserved", "burst"), default="both")
        command.add_argument("--config", type=Path, help="TOML sizing/rate overrides")
        if name == "run":
            command.add_argument("--output", type=Path)
            command.add_argument("--billing-wait-seconds", type=int, default=120,
                                 help="Maximum Vercel preparation-billing wait before tests (default 120)")
    for name in ("report", "billing", "cleanup"):
        command = sub.add_parser(name, help={"report": "Regenerate results offline", "billing": "Refresh provider usage without new tests",
                                            "cleanup": "Clean resources recorded in this campaign only"}[name])
        command.add_argument("path", type=Path)
        if name == "billing":
            command.add_argument("--beam-csv", type=Path)
        if name == "cleanup":
            command.add_argument("--projects", action="store_true", help="Also remove the run's empty Vercel billing projects")
    args = parser.parse_args()
    try:
        if args.command in ("run", "check"):
            selected = selected_providers(args.all, args.providers)
            configs = configurations(selected, args.runs, args.idle_seconds, args.modal_mode, args.config)
            preflight(selected)
            if args.command == "check":
                print("Ready: " + ", ".join(configs) + ". No provider calls made.")
                return 0
            if not 0 <= args.billing_wait_seconds <= 3600:
                raise ValueError("--billing-wait-seconds must be between 0 and 3600")
            output = args.output or Path("results") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            if output.exists():
                raise ValueError("Output already exists; choose a new directory to preserve prior attempts")
            from .campaign import run
            state = asyncio.run(run(configs, output.resolve(), args.billing_wait_seconds))
            print((output / "results.md").read_text())
            print("Results: " + str(output.resolve()))
            return 0 if state["status"] == "finished" else 1
        cleanup_complete = True
        if args.command == "billing":
            from .billing import refresh
            asyncio.run(refresh(args.path, args.beam_csv))
        elif args.command == "cleanup":
            from .campaign import cleanup
            cleanup_complete = asyncio.run(cleanup(args.path, args.projects))
        from .campaign_report import report
        print(report(args.path))
        return 0 if cleanup_complete else 1
    except KeyboardInterrupt:
        print("Interrupted. Evidence is preserved; use cleanup with the campaign directory.", file=sys.stderr)
        return 130
    except (ValueError, OSError, RuntimeError, KeyError) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
