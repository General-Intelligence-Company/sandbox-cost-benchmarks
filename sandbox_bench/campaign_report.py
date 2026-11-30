"""Render the same comparison as Markdown, JSON, and terminal text."""

import json
from pathlib import Path

from .cost_pricing import report as cost_report
from .runner import Evidence, now


def money(value):
    if value is None:
        return "Pending"
    if isinstance(value, list):
        return f"${value[0]:.4f}–${value[1]:.4f}"
    return f"${value:.4f}"


def report(path):
    path = Path(path)
    state = Evidence.read_state(path)
    result = {"run_id": state["run_id"], "generated_at": now(), "status": state["status"],
              "rows": [], "jobs": {}, "methodology": {
                  "task": "Start dev server, use the app in Chromium, screenshot, edit source, verify and screenshot again",
                  "pair": "Two independent sandbox arms; each completes two tasks with the configured idle gap",
                  "estimate": "Compute from measured lifetimes and CPU/memory telemetry at recorded configurable tariffs",
                  "provider": "Attributable provider usage, excluding preparation when separable; credits shown separately",
                  "per_1000": "All attempted-case costs divided by verified completed tasks, multiplied by 1000"}}
    lines = ["# Sandbox browser cost comparison", "", "Costs in USD. Each strategy runs two browser tasks per pair.", "",
        "| Provider / configuration | Strategy | Completed tasks | Compute estimate / 1,000 tasks | Provider usage / 1,000 tasks | After credits / 1,000 tasks | Billing status |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |"]
    for key, job in state["jobs"].items():
        computed = None
        billing = json.loads((path / job["billing"]).read_text()) if job.get("billing") else {}
        details = {"status": job["status"], "billing": billing, "error": job.get("error"),
                   "billing_error": job.get("billing_error"), "preparation": job.get("preparation", []),
                   "cleanup_pending": job.get("cleanup_pending", False),
                   "cleanup_errors": job.get("cleanup_errors", []),
                   "retained_billing_projects": job.get("retained_billing_projects", {})}
        if job.get("run"):
            try:
                computed = cost_report(path / job["run"])
                details["telemetry"] = computed
            except Exception as exc:
                details["report_error"] = str(exc)
        result["jobs"][key] = details
        for arm, label in (("paused", "Pause between tasks"), ("running", "Stay running")):
            usage = computed["arms"][arm] if computed else {}
            billed = billing.get("arms", {}).get(arm, {})
            tasks = usage.get("completed_tasks", 0)
            actual = billed.get("usage_usd")
            net = billed.get("net_usd")
            attributable = computed and computed["estimate_complete"]
            scaled = actual * 1000 / tasks if actual is not None and tasks and attributable else None
            row = {"configuration": key, "provider": job["provider"], "strategy": arm,
                   "completed_tasks": tasks, "compute_estimate_usd": usage.get("compute_usd_range"),
                   "compute_estimate_per_1000_usd": usage.get("compute_per_1000_completed_tasks_usd_range"),
                   "provider_usage_usd": actual, "provider_usage_per_1000_usd": scaled,
                   "provider_net_usd": net, "provider_net_per_1000_usd": net * 1000 / tasks if net is not None and tasks and attributable else None,
                   "billing_status": billed.get("status", "unavailable"), "run_status": job["status"]}
            result["rows"].append(row)
            lines.append(f"| {key} | {label} | {tasks} | {money(row['compute_estimate_per_1000_usd'])} | {money(scaled)} | {money(row['provider_net_per_1000_usd'])} | {row['billing_status']} |")
    lines += ["", "Compute estimates exclude snapshot storage, network, subscriptions and taxes. Provider usage can include those metered items.",
              "Provisional means the provider may still update its usage export. Pending means no complete attributable charge is available yet, not zero cost.",
              "Preparation costs, component receipts, telemetry coverage and retained resources are in results.json and each provider's ledger."]
    for key, details in result["jobs"].items():
        if details["cleanup_pending"]:
            lines += ["", f"{key}: cleanup requires attention; see its resource ledger."]
        for field in ("error", "billing_error", "report_error"):
            if details.get(field):
                lines += ["", f"{key} {field.replace('_', ' ')}: {details[field]}"]
    (path / "results.json").write_text(json.dumps(result, indent=2) + "\n")
    text = "\n".join(lines) + "\n"
    (path / "results.md").write_text(text)
    return text
