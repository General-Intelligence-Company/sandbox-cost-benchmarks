"""Summarize cost evidence without inventing usage for missing samples."""

import json
from datetime import datetime
from pathlib import Path
import zipfile
from .runner import Evidence


def cpu(sample):
    raw = sample["raw"]
    text = raw.get("/sys/fs/cgroup/cpu.stat")
    if text:
        values = dict(line.split() for line in text.splitlines())
        if "usage_usec" in values:
            return int(values["usage_usec"]) / 1e6, "cgroup_v2"
    text = raw.get("/sys/fs/cgroup/cpuacct/cpuacct.usage")
    if text:
        return int(text) / 1e9, "cgroup_v1"
    text = raw.get("/proc/stat")
    if text and sample.get("clock_ticks_per_second"):
        values = [int(value) for value in text.splitlines()[0].split()[1:9]]
        # Guest-wide active CPU; guest/guest_nice already belong to user/nice.
        return (sum(values) - values[3] - values[4]) / sample[
            "clock_ticks_per_second"
        ], "guest_proc_stat"
    return None, None


def memory(sample):
    raw = sample["raw"]
    for key in [
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ]:
        if raw.get(key):
            return int(raw[key]), key
    text = raw.get("/proc/meminfo")
    if text:
        fields = {
            line.split(":")[0]: int(line.split()[1]) * 1024
            for line in text.splitlines()
        }
        if "MemAvailable" in fields:
            return fields["MemTotal"] - fields["MemAvailable"], "guest_meminfo_proxy"
    return None, None


def report(path, cpu_floor_cores=0.0, memory_floor_gib=0.0):
    path = Path(path)
    state = Evidence.read_state(path)
    results = []
    trials = {(r["case"], r["index"]): r for r in state["trials"]}
    for case in state.get("cost_cases", []):
        row = trials.get((case["arm"], case["index"]), {})
        earliest = row.get("dispatched_at", "")
        samples = {}
        archive_errors = []
        for name in case["archives"]:
            try:
                with zipfile.ZipFile(path / name) as archive:
                    invalid = archive.testzip()
                    if invalid:
                        raise ValueError("CRC failure: " + invalid)
                    member = next(
                        n
                        for n in archive.namelist()
                        if n.endswith("/cost-resources.jsonl")
                    )
                    for number, line in enumerate(
                        archive.read(member).decode().splitlines(), 1
                    ):
                        try:
                            sample = json.loads(line)
                        except ValueError as exc:
                            archive_errors.append(
                                {"path": name, "line": number, "error": str(exc)}
                            )
                            continue
                        if sample["at"] >= earliest:
                            samples[(sample["epoch"], sample["sequence"])] = sample
            except (
                OSError,
                ValueError,
                KeyError,
                StopIteration,
                zipfile.BadZipFile,
            ) as exc:
                archive_errors.append(
                    {"path": name, "error": type(exc).__name__ + ": " + str(exc)}
                )
        series = sorted(samples.values(), key=lambda s: (s["epoch"], s["sequence"]))
        seconds = consumed = chargeable_cpu = memory_seconds = sampler_cpu = 0.0
        memory_observed_seconds = chargeable_memory_gib_seconds = 0.0
        skipped = 0
        sources = set()
        peaks = []
        phase_usage = {}
        for a, b in zip(series, series[1:]):
            dt = b["guest_monotonic"] - a["guest_monotonic"]
            wall = (
                datetime.fromisoformat(b["at"]) - datetime.fromisoformat(a["at"])
            ).total_seconds()
            av, source = cpu(a)
            bv, bsource = cpu(b)
            # Never bridge a reboot, pause gap, missing interval or counter reset.
            if (
                a["epoch"] != b["epoch"]
                or b["sequence"] != a["sequence"] + 1
                or not 0 < dt <= 1
                or abs(wall - dt) > 0.1
                or av is None
                or bv is None
                or source != bsource
                or bv < av
            ):
                skipped += 1
                continue
            seconds += dt
            consumed += bv - av
            sources.add(source)
            chargeable_cpu += max(bv - av, cpu_floor_cores * dt)
            sampler_cpu += max(0, b["sampler_cpu_s"] - a["sampler_cpu_s"])
            # A paused VM can freeze its wall clock too. Use the markers written
            # inside the guest; controller phase durations remain separate.
            phase = (
                a.get("phase", "unknown")
                if a.get("phase") == b.get("phase")
                else "phase_transition"
            )
            usage = phase_usage.setdefault(
                phase, {"observed_seconds": 0.0, "observed_cpu_seconds": 0.0}
            )
            usage["observed_seconds"] += dt
            usage["observed_cpu_seconds"] += bv - av
            am, msource = memory(a)
            bm, bmsource = memory(b)
            if am is not None and bm is not None and msource == bmsource:
                memory_seconds += (am + bm) / 2 * dt
                memory_observed_seconds += dt
                chargeable_memory_gib_seconds += (
                    max(am / 1024**3, memory_floor_gib)
                    + max(bm / 1024**3, memory_floor_gib)
                ) / 2 * dt
                peaks.extend([am, bm])
        duration_by_phase = {}
        for p in case["phases"]:
            duration_by_phase[p["phase"]] = duration_by_phase.get(
                p["phase"], 0
            ) + p.get("duration_s", 0)
        results.append(
            {
                "arm": case["arm"],
                "index": case["index"],
                "status": "interrupted"
                if case["status"] == "running" and state["status"] == "interrupted"
                else case["status"],
                "error": case.get("error"),
                "completed_tasks": case["completed_tasks"],
                "guest_completed_tasks": case.get(
                    "guest_completed_tasks", case["completed_tasks"]
                ),
                "s3_checks": case.get("s3_checks", []),
                "observed_cpu_seconds": consumed if seconds else None,
                "observed_chargeable_cpu_seconds": chargeable_cpu if seconds else None,
                "observed_sampler_cpu_seconds": sampler_cpu if seconds else None,
                "observed_seconds": seconds,
                "mean_observed_cpu_cores": consumed / seconds if seconds else None,
                "observed_memory_gib_seconds": memory_seconds / 1024**3
                if peaks
                else None,
                "peak_sampled_memory_bytes": max(peaks) if peaks else None,
                "memory_observed_seconds": memory_observed_seconds,
                "observed_chargeable_memory_gib_seconds": chargeable_memory_gib_seconds,
                "samples": len(series),
                "skipped_intervals": skipped,
                "cpu_sources": sorted(sources),
                "archive_errors": archive_errors,
                "phase_seconds": duration_by_phase,
                "phase_usage": phase_usage,
                "phase_usage_source": "guest markers; between_tasks includes idle and pause/resume work",
                "initial_native_call_s": row.get("provider_lifecycle_s"),
                "initial_workflow_s": row.get("full_workflow_s"),
                "initial_guest_completion_s": row.get("guest_steps_complete_s"),
                "checkpoints": len(case["checkpoints"]),
            }
        )
    arms = {}
    for arm in ["paused", "running"]:
        rows = [r for r in results if r["arm"] == arm]
        tasks = sum(r["completed_tasks"] for r in rows)
        observed = sum(r["observed_seconds"] for r in rows)
        usage = sum(r["observed_cpu_seconds"] or 0 for r in rows)
        assigned = (
            state["config"]["count"] - state["config"]["cost"].get("first_index", 1) + 1
        )
        arms[arm] = {
            "assigned": assigned,
            "attempted": len(rows),
            "passed": sum(r["status"] == "passed" for r in rows),
            "unrun": assigned - len(rows),
            "completed_tasks": tasks,
            "observed_seconds": observed,
            "observed_cpu_seconds": usage if observed else None,
            "observed_cpu_seconds_per_1000_completed_tasks": usage / tasks * 1000
            if tasks and observed
            else None,
        }
    cleanup = {
        "remaining_vms": [k for k, v in state["owned"].items() if not v.get("deleted")],
        "remaining_snapshots": [r for r in state["snapshots"] if not r.get("deleted")],
        "s3": state.get("s3_cleanup"),
        "unconfirmed_operations": [
            o
            for o in state["operations"]
            if o["status"] == "unconfirmed" and not o.get("reconciled_absent_at")
        ],
    }
    return {
        "provider": state["config"]["provider"],
        "run_id": state["run_id"],
        "status": state["status"],
        "config": state["config"]["cost"],
        "arms": arms,
        "cases": results,
        "cleanup": cleanup,
        "meaning": "Observed CPU only. Unsampled startup/shutdown and skipped intervals are not zero usage. Pricing must retain coverage gaps. All attempt costs are retained.",
    }


if __name__ == "__main__":
    import sys

    print(json.dumps(report(sys.argv[1]), indent=2))
