"""Offline cost calculations. Tariffs are inputs; telemetry is not an invoice."""

import csv
import math
from datetime import datetime
from pathlib import Path

from .cost_report import report as telemetry_report
from .runner import Evidence


# These are the inputs to our November experiment, not a live pricing service.
# A generated config contains every rate so users can use their own contract.
EXAMPLES = {
    "boat": {"instance_hour_usd": 0.036},
    "exe": {"instance_hour_usd": 0.21},
    "beam": {"cpu_hour_usd": 0.0252, "memory_gib_hour_usd": 0.0054},
    "modal": {"cpu_hour_usd": 0.1419, "memory_gib_hour_usd": 0.024},
    "blaxel": {"memory_gib_hour_usd": 0.0414},
    "tensorlake": {
        "cpu_model": "active",
        "cpu_hour_usd": 0.042,
        "memory_gib_hour_usd": 0.009,
        "disk_gib_hour_usd": 0.0001,
        "minimum_cpu_fraction": 0.2,
    },
    "vercel": {
        "cpu_model": "active",
        "cpu_hour_usd": 0.128,
        "memory_gib_hour_usd": 0.0212,
        "memory_billing_increment_seconds": 60,
        "start_usd": 0.0000006,
    },
}
DEFAULTS = {
    "currency": "USD",
    "source": "User-supplied rates",
    "as_of": "",
    "cpu_model": "allocated",
    "instance_hour_usd": 0.0,
    "cpu_hour_usd": 0.0,
    "memory_gib_hour_usd": 0.0,
    "disk_gib_hour_usd": 0.0,
    "start_usd": 0.0,
    "minimum_cpu_fraction": 0.0,
    "memory_billing_increment_seconds": 0,
}


def rates(values):
    if not isinstance(values, dict):
        raise ValueError("Pricing must be a TOML table")
    unknown = set(values) - DEFAULTS.keys()
    if unknown:
        raise ValueError("Unknown pricing fields: " + ", ".join(sorted(unknown)))
    result = {**DEFAULTS, **values}
    if result["currency"] != "USD" or result["cpu_model"] not in (
        "allocated",
        "active",
    ):
        raise ValueError("Pricing requires USD and cpu_model = allocated or active")
    for key, default in DEFAULTS.items():
        if isinstance(default, (int, float)):
            value = result[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(
                    "pricing." + key + " must be a finite nonnegative number"
                )
    if result["minimum_cpu_fraction"] > 1:
        raise ValueError("minimum_cpu_fraction must be between 0 and 1")
    if not any(result[k] for k in result if k.endswith("_usd")):
        raise ValueError("Supply at least one nonzero pricing rate")
    if not isinstance(result["source"], str) or not isinstance(result["as_of"], str):
        raise ValueError("Pricing source and as_of must be strings")
    return result


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def active_windows(state):
    """Bound billable lifetime with native dispatch/return, retaining gaps."""
    provider = state["config"]["provider"]
    active, windows = {}, {sid: [] for sid in state["owned"]}
    for operation in sorted(state["operations"], key=lambda item: item["at"]):
        if operation["status"] != "returned":
            continue
        kind = operation["kind"]
        sid = operation.get("result") if kind == "create" else operation.get("id")
        if not isinstance(sid, str) or sid not in windows:
            continue
        start = timestamp(operation["at"])
        end = start + operation.get("duration_s", 0)
        if kind in ("create", "resume"):
            if sid in active:
                raise ValueError("Overlapping active intervals for " + sid)
            active[sid] = start, end
        stops = kind in ("pause", "delete", "billing_final_stop")
        if kind == "snapshot":
            stops = provider in ("boat", "vercel", "exe") or (
                provider == "modal"
                and operation.get("result", {}).get("kind") == "memory"
            )
        if stops and sid in active:
            request, returned = active.pop(sid)
            windows[sid].append(
                {
                    "lower_s": max(0, start - returned),
                    "upper_s": max(0, end - request),
                    "stop_kind": kind,
                    "start_request": request,
                    "stop_request": start,
                }
            )
    trials = {(row["case"], row["index"]): row for row in state["trials"]}
    for case in state.get("cost_cases", []):
        for phase in case["phases"]:
            if (
                phase["phase"] not in ("final_shutdown", "stop_snapshot_source")
                or phase.get("status") != "passed"
            ):
                continue
            first, last = (
                timestamp(phase["started_at"]),
                timestamp(phase["finished_at"]),
            )
            sid = (
                case.get("final_sandbox_id")
                if phase["phase"] == "final_shutdown"
                else trials.get((case["arm"], case["index"]), {}).get("sandbox_id")
            )
            for window in windows.get(sid, []):
                if (
                    window["stop_kind"] == "delete"
                    and first <= window["stop_request"] <= last
                ):
                    window["upper_s"] = max(
                        window["upper_s"], last - window["start_request"]
                    )
    unresolved = []
    for sid, (start, _) in active.items():
        owned = state["owned"][sid]
        if owned.get("deleted") and owned.get("verified_at"):
            windows[sid].append(
                {
                    "lower_s": 0,
                    "upper_s": max(0, timestamp(owned["verified_at"]) - start),
                    "stop_kind": "independent_absence",
                }
            )
        else:
            unresolved.append(sid)
    return windows, unresolved


def estimate(
    config, pricing, windows, observed=0.0, cpu=0.0, chargeable_cpu=0.0,
    memory_observed=0.0, chargeable_memory=0.0,
):
    low = max(observed, sum(w["lower_s"] for w in windows))
    high = max(observed, sum(w["upper_s"] for w in windows))
    cpus, memory, disk = (
        config["cpus"],
        config["memory_mb"] / 1024,
        config["disk_mb"] / 1024,
    )
    result = []
    for i, seconds in enumerate((low, high)):
        if pricing["cpu_model"] == "active" or "modal_cpu_request" in config:
            unknown = max(0, seconds - observed)
            cpu_seconds = chargeable_cpu + unknown * (
                config.get("modal_cpu_request", cpus * pricing["minimum_cpu_fraction"])
                if i == 0
                else cpus
            )
        else:
            cpu_seconds = seconds * cpus
        quantum = pricing["memory_billing_increment_seconds"]
        memory_seconds = (
            sum(
                math.ceil(w[("lower_s", "upper_s")[i]] / quantum) * quantum
                for w in windows
            )
            if quantum
            else seconds
        )
        memory_gib_seconds = memory_seconds * memory
        if "modal_memory_request_mb" in config:
            memory_gib_seconds = chargeable_memory + max(0, seconds - memory_observed) * (
                config["modal_memory_request_mb"] / 1024 if i == 0 else memory
            )
        value = (
            seconds * pricing["instance_hour_usd"]
            + cpu_seconds * pricing["cpu_hour_usd"]
            + memory_gib_seconds * pricing["memory_gib_hour_usd"]
            + seconds * disk * pricing["disk_gib_hour_usd"]
        ) / 3600
        result.append(value + len(windows) * pricing["start_usd"])
    return {
        "compute_usd_range": result,
        "active_seconds_range": [low, high],
        "observed_seconds": observed,
        "observed_cpu_seconds": cpu,
        "unobserved_seconds_range": [max(0, low - observed), max(0, high - observed)],
    }


BILLING_FIELDS = [
    "run_id",
    "scope",
    "resource_id",
    "usage_usd",
    "net_usd",
    "status",
    "source",
]


def billing_template(state, path):
    with Path(path).open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=BILLING_FIELDS)
        writer.writeheader()
        for sid in state["owned"]:
            writer.writerow(
                {"run_id": state["run_id"], "scope": "resource", "resource_id": sid}
            )


def billing_records(state, path=None):
    if path is None:
        records = []
        for sid, owned in state["owned"].items():
            capture = owned.get("provider_billing", {})
            if capture.get("status") == "captured":
                records.append(
                    {
                        "run_id": state["run_id"],
                        "scope": "resource",
                        "resource_id": sid,
                        "usage_usd": capture["usage"]["dollars"],
                        "net_usd": None,
                        "status": "metered",
                        "source": "Boat stopped-sandbox usage API",
                    }
                )
    else:
        with Path(path).open(newline="") as stream:
            reader = csv.DictReader(stream)
            if set(reader.fieldnames or ()) != set(BILLING_FIELDS):
                raise ValueError(
                    "Billing CSV columns must be: " + ",".join(BILLING_FIELDS)
                )
            records = []
            for row in reader:
                if row["run_id"] != state["run_id"]:
                    raise ValueError("Billing row belongs to a different run")
                if row["scope"] not in ("run", "resource"):
                    raise ValueError("Billing scope must be run or resource")
                if (
                    row["scope"] == "resource"
                    and row["resource_id"] not in state["owned"]
                ):
                    raise ValueError(
                        "Billing resource is not owned by this run: "
                        + row["resource_id"]
                    )
                if row["scope"] == "run" and row["resource_id"]:
                    raise ValueError("Run-level billing must leave resource_id empty")
                if not row["usage_usd"].strip():
                    continue  # An unfilled template entry is missing, not zero cost.
                if (
                    row["status"] not in ("provisional", "final", "metered")
                    or not row["source"].strip()
                ):
                    raise ValueError(
                        "Billing rows need status provisional/final/metered and a source"
                    )
                for key in ("usage_usd", "net_usd"):
                    row[key] = float(row[key]) if row[key].strip() else None
                    if row[key] is not None and (
                        not math.isfinite(row[key]) or row[key] < 0
                    ):
                        raise ValueError("Billing costs must be finite and nonnegative")
                records.append(row)
    keys = [(row["scope"], row["resource_id"]) for row in records]
    if len(set(keys)) != len(keys):
        raise ValueError(
            "Combine billing entries into one total per resource or one run total"
        )
    run_total = any(row["scope"] == "run" for row in records)
    if run_total and len(records) != 1:
        raise ValueError("Do not mix run totals and resource rows")
    missing = (
        []
        if run_total
        else sorted(set(state["owned"]) - {r["resource_id"] for r in records})
    )
    uncertain_creates = [
        o["operation_id"]
        for o in state["operations"]
        if o["kind"] == "create"
        and o["status"] == "unconfirmed"
        and not o.get("reconciled_absent_at")
    ]
    complete = (
        bool(records)
        and not missing
        and not uncertain_creates
        and not state.get("reconciliation_error")
    )
    return {
        "coverage": "complete" if complete else "partial" if records else "unavailable",
        "scope": "run" if run_total else "resources",
        "records": records,
        "missing_resource_ids": missing,
        "uncertain_create_ids": uncertain_creates,
        "recorded_usage_usd": sum(r["usage_usd"] for r in records) if records else None,
        "total_usage_usd": sum(r["usage_usd"] for r in records) if complete else None,
        "net_usd": sum(r["net_usd"] for r in records)
        if complete and all(r["net_usd"] is not None for r in records)
        else None,
    }


def report(path, pricing=None, billing=None):
    state = Evidence.read_state(path)
    if "cost_contract" not in state:
        raise ValueError("Cost reporting requires a paired cost run")
    pricing = rates(
        pricing if pricing is not None else state["config"].get("pricing", {})
    )
    telemetry = telemetry_report(
        path,
        cpu_floor_cores=state["config"].get(
            "modal_cpu_request", state["config"]["cpus"] * pricing["minimum_cpu_fraction"]
        ),
        memory_floor_gib=state["config"].get("modal_memory_request_mb", 0) / 1024,
    )
    windows, unresolved = active_windows(state)
    trials = {(t["case"], t["index"]): t for t in state["trials"]}
    cases = []
    for case, usage in zip(state["cost_cases"], telemetry["cases"]):
        initial = trials.get((case["arm"], case["index"]), {}).get("sandbox_id")
        ids = list(
            dict.fromkeys(
                sid
                for sid in [
                    initial,
                    case.get("final_sandbox_id"),
                    *(
                        p.get("sandbox_id")
                        for p in case["phases"]
                        if p["phase"] == "wake"
                    ),
                ]
                if sid
            )
        )
        spans = [w for sid in ids for w in windows[sid]]
        cost = estimate(
            state["config"],
            pricing,
            spans,
            usage["observed_seconds"],
            usage["observed_cpu_seconds"] or 0,
            usage["observed_chargeable_cpu_seconds"] or 0,
            usage["memory_observed_seconds"],
            usage["observed_chargeable_memory_gib_seconds"],
        )
        cases.append({**usage, **cost, "sandbox_ids": ids})
    assigned = {sid for case in cases for sid in case["sandbox_ids"]}
    # A returned create can precede a crashed case checkpoint. Keep that cost
    # unassigned rather than silently treating it as a preparation fixture.
    preparation, unassigned = [], []
    for sid in set(state["owned"]) - assigned:
        spans = windows[sid]
        if state["config"]["provider"] == "blaxel" and state["owned"][sid][
            "name"
        ].endswith("-tools"):
            build = next(
                o
                for o in state["operations"]
                if o.get("result") == sid and o["kind"] == "create"
            )
            spans = [{"lower_s": 0, "upper_s": build["duration_s"]}]
        row = {"sandbox_id": sid, **estimate(state["config"], pricing, spans)}
        (
            preparation
            if state["owned"][sid]["name"].endswith("-tools")
            else unassigned
        ).append(row)
    billing_result = billing_records(state, billing)
    billed = {
        r["resource_id"]: r
        for r in billing_result["records"]
        if r["scope"] == "resource"
    }
    arms = {}
    for arm in ("paused", "running"):
        rows = [c for c in cases if c["arm"] == arm]
        tasks = sum(c["completed_tasks"] for c in rows)
        total = [sum(c["compute_usd_range"][i] for c in rows) for i in (0, 1)]
        ids = {sid for row in rows for sid in row["sandbox_ids"]}
        actual = (
            sum(billed[sid]["usage_usd"] for sid in ids)
            if ids and ids <= billed.keys()
            else None
        )
        arms[arm] = {
            **telemetry["arms"][arm],
            "compute_usd_range": total,
            "compute_per_1000_completed_tasks_usd_range": [
                v * 1000 / tasks for v in total
            ]
            if tasks
            else None,
            "provider_recorded_usage_usd": actual,
            "provider_usage_per_1000_completed_tasks_usd": actual * 1000 / tasks
            if actual is not None and tasks
            else None,
        }
    total = [
        sum(c["compute_usd_range"][i] for c in cases + preparation + unassigned)
        for i in (0, 1)
    ]
    uncertain = [
        o["operation_id"]
        for o in state["operations"]
        if o["status"] == "unconfirmed" and not o.get("reconciled_absent_at")
    ]
    complete = (
        not unresolved
        and not unassigned
        and not uncertain
        and not state.get("reconciliation_error")
    )
    if not complete:
        total = None
        for arm in arms.values():
            arm["compute_per_1000_completed_tasks_usd_range"] = None
            arm["provider_usage_per_1000_completed_tasks_usd"] = None
    return {
        "provider": telemetry["provider"],
        "run_id": state["run_id"],
        "status": telemetry["status"],
        "pricing": pricing,
        "methodology": state["cost_contract"],
        "arms": arms,
        "cases": cases,
        "preparation": preparation,
        "unassigned": unassigned,
        "estimate_complete": complete,
        "unbounded_resource_ids": unresolved,
        "uncertain_operation_ids": uncertain,
        "reconciliation_error": state.get("reconciliation_error"),
        "telemetry_archive_errors": [
            {"arm": c["arm"], "index": c["index"], "errors": c["archive_errors"]}
            for c in cases
            if c["archive_errors"]
        ],
        "full_experiment_compute_usd_range": total,
        "billing": billing_result,
        "cleanup": telemetry["cleanup"],
        "excludes": [
            "Snapshot storage",
            "Network egress",
            "Image build charges not represented by owned VMs",
            "Subscriptions, taxes and credits",
        ],
        "meaning": "Per-1,000 task estimates include failed attempted-case compute in the numerator. Preparation is separate. Ranges retain unobserved startup/shutdown and CPU coverage gaps. Provider-recorded usage may include costs excluded from the compute estimate.",
    }


def markdown(result):
    def money(value):
        return "Unavailable" if value is None else f"${value[0]:.4f}–${value[1]:.4f}"

    lines = [
        f"# {result['provider']} cost experiment",
        "",
        "| Strategy | Completed tasks | Estimated compute | Estimate per 1,000 tasks | Provider usage per 1,000 tasks |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for key, label in (("paused", "Pause between tasks"), ("running", "Keep running")):
        arm = result["arms"][key]
        actual = arm["provider_usage_per_1000_completed_tasks_usd"]
        recorded = "Unavailable" if actual is None else f"${actual:.4f}"
        lines.append(
            f"| {label} | {arm['completed_tasks']} | {money(arm['compute_usd_range'])} | {money(arm['compute_per_1000_completed_tasks_usd_range'])} | {recorded} |"
        )
    lines += [
        "",
        "Full experiment estimate, including preparation: "
        + money(result["full_experiment_compute_usd_range"]),
    ]
    billing = result["billing"]
    lines += [
        "",
        "Provider-recorded usage: "
        + (
            f"${billing['total_usage_usd']:.6f}"
            if billing["total_usage_usd"] is not None
            else billing["coverage"]
        ),
        "",
        result["meaning"],
        "",
        "Estimate excludes: " + ", ".join(result["excludes"]) + ".",
        "",
    ]
    return "\n".join(lines)
