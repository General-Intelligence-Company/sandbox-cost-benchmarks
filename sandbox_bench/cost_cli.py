"""Public commands for reproducing the paired cost methodology."""

import asyncio
import json
import tomllib
from pathlib import Path

from .cli import doctor, example
from .cost_experiment import (
    STRATEGIES,
    CostRunner,
    CostS3Fixture,
    config,
    execute,
    verify_run,
)
from .cost_pricing import DEFAULTS, EXAMPLES, billing_template, markdown, report
from .providers import PROVIDERS
from .runner import Evidence


def example_config(provider):
    text = example(provider).replace('suite = "commands"', 'suite = "workflow"')
    text = text.replace("batch_size = 5", "batch_size = 2").replace(
        "concurrency = 5", "concurrency = 2"
    )
    text += """
# count is matched pairs: each arm runs two tasks, so count = 5 runs 20 tasks.
# Pairs run sequentially, with two arms running together.
[cost]
idle_seconds = 60
sample_interval_seconds = 0.25

# Example inputs from the November 2026 experiment, not a live rate quote.
# Edit these for your plan, region, reserved resources and contract.
# Fixed instance rates assume the example shape; adjust when changing it.
[pricing]
"""
    values = {
        **DEFAULTS,
        **EXAMPLES[provider],
        "source": "November 2026 benchmark rate inputs; replace with your account rates",
        "as_of": "2026-11-25",
    }
    text += "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())
    return text


def add_commands(parser):
    parser.set_defaults(cost_handler=handle)
    sub = parser.add_subparsers(dest="cost_command", required=True)
    init = sub.add_parser("init", help="Write an editable cost config; no API calls")
    init.add_argument("--provider", choices=STRATEGIES, required=True)
    init.add_argument("--output", default="cost.toml")
    plan = sub.add_parser(
        "plan", help="Show methodology, rates and local credential checks"
    )
    plan.add_argument("--config", default="cost.toml")
    run = sub.add_parser("run", help="Run paired tasks; creates billable resources")
    run.add_argument("--config", default="cost.toml")
    run.add_argument("--output", default="outputs")
    results = sub.add_parser(
        "report", help="Calculate costs offline from existing evidence"
    )
    results.add_argument("run_dir")
    results.add_argument(
        "--prices", help="TOML file with a [pricing] section; never changes the run"
    )
    results.add_argument(
        "--billing", help="Provider billing CSV, matched to this exact run"
    )
    results.add_argument("--format", choices=("json", "markdown"), default="markdown")
    results.add_argument("--output", help="Write a new report file instead of stdout")
    template = sub.add_parser(
        "billing-template", help="Write a CSV with the run-owned resource IDs"
    )
    template.add_argument("run_dir")
    template.add_argument("--output", default="billing.csv")
    verify = sub.add_parser(
        "verify",
        help="Verify retained S3 writes without replaying tasks, then clean up",
    )
    verify.add_argument("run_dir")
    cleanup = sub.add_parser(
        "cleanup", help="Clean up only this cost run; preserve unverified S3 writes"
    )
    cleanup.add_argument("run_dir")
    cleanup.add_argument("--confirm-delete", nargs="+", default=[], metavar="OWNED_ID")


async def cleanup_run(path, confirm_delete):
    evidence = Evidence(path)
    if evidence.state.get("cost_contract", {}).get("version") != 3:
        raise ValueError("Use cost cleanup for a public cost-mode run")
    c = evidence.state["config"]
    if set(confirm_delete) - evidence.state["owned"].keys():
        raise ValueError("confirm-delete only accepts IDs owned by this run")
    provider = PROVIDERS[c["provider"]](c)
    try:
        fixture = CostS3Fixture(c["s3"], evidence)
        runner = CostRunner(c, provider, evidence, fixture)
        await runner.cleanup(confirm_delete)
        evidence.state["status"] = runner.completion_status()
    finally:
        await provider.close()
        evidence.save()
    result = report(path)
    evidence.write(evidence.path / "cost-summary.json", result)
    print(json.dumps(result["cleanup"], indent=2))
    return (
        0
        if (
            not result["cleanup"]["remaining_vms"]
            and not result["cleanup"]["remaining_snapshots"]
            and result["cleanup"]["s3"].get("remaining") == 0
            and not result["cleanup"]["unconfirmed_operations"]
        )
        else 2
    )


def handle(args):
    command = args.cost_command
    if command == "init":
        with Path(args.output).open("x") as stream:
            stream.write(example_config(args.provider))
        print(args.output)
    elif command in ("plan", "run"):
        c = config(args.config)
        if command == "plan":
            check = doctor(c)
            print(
                json.dumps(
                    {
                        "provider": c["provider"],
                        "pairs": c["count"],
                        "case_sandboxes": 2 * c["count"],
                        "tasks": 4 * c["count"],
                        "max_active_cases": 2,
                        "additional_resources": "One tools fixture plus saved-state resources; snapshot restores may create new IDs.",
                        "sleep_strategy": c["cost"]["sleep_strategy"],
                        "idle_seconds": c["cost"]["idle_seconds"],
                        "minimum_idle_wall_seconds": c["count"]
                        * c["cost"]["idle_seconds"],
                        "pricing": c["pricing"],
                        "doctor": check,
                    },
                    indent=2,
                )
            )
            return 0 if check["ok"] else 1
        return 0 if asyncio.run(execute(c, args.output)) == "finished" else 2
    elif command == "report":
        prices = None
        if args.prices:
            values = tomllib.loads(Path(args.prices).read_text())
            if "pricing" not in values:
                raise ValueError("The tariff file must contain a [pricing] table")
            prices = values["pricing"]
        result = report(args.run_dir, prices, args.billing)
        text = (
            json.dumps(result, indent=2) + "\n"
            if args.format == "json"
            else markdown(result)
        )
        if args.output:
            with Path(args.output).open("x") as stream:
                stream.write(text)
            print(args.output)
        else:
            print(text, end="")
    elif command == "billing-template":
        state = Evidence.read_state(args.run_dir)
        if "cost_contract" not in state:
            raise ValueError("A paired cost run is required")
        billing_template(state, args.output)
        print(args.output)
    elif command == "verify":
        return 0 if asyncio.run(verify_run(args.run_dir)) == "finished" else 2
    elif command == "cleanup":
        return asyncio.run(cleanup_run(args.run_dir, args.confirm_delete))
    return 0
