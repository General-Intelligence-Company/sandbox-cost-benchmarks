"""Paired cost experiment using the shared workload and provider adapters."""

import asyncio
from contextlib import asynccontextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import tarfile
import time
import tomllib
import uuid
import math

from .cli import configuration_values, doctor
from .providers import PROVIDERS
from .runner import Evidence, Runner, S3Fixture, assets, now, python
from .cost_pricing import rates

STRATEGIES = {
    "boat": "native",
    "tensorlake": "native",
    "exe": "native",
    "vercel": "native",
    "blaxel": "native",
    "beam": "disk",
    "modal": "memory",
}


def config(path):
    raw = tomllib.loads(Path(path).read_text())
    options = raw.pop("cost", {})
    pricing = rates(raw.pop("pricing", {}))
    if not isinstance(options, dict):
        raise ValueError("cost must be a TOML table")
    if set(options) - {"idle_seconds", "sample_interval_seconds"}:
        raise ValueError("Unknown cost setting")
    idle = options.get("idle_seconds", 60)
    if (
        type(idle) not in (int, float)
        or not math.isfinite(idle)
        or not 1 <= idle <= 3600
    ):
        raise ValueError("idle_seconds must be 1..3600")
    if options.get("sample_interval_seconds", 0.25) != 0.25:
        raise ValueError("This experiment uses 250 ms sampling")
    provider = raw.get("provider")
    if provider not in STRATEGIES:
        raise ValueError("Choose a cost provider: " + ", ".join(STRATEGIES))
    raw.update(
        suite="workflow",
        prepared=True,
        lifecycles=["fresh", "resume"]
        if STRATEGIES[provider] == "native"
        else ["fresh"],
    )
    c = configuration_values(raw)
    if c["count"] > 10:
        raise ValueError(
            "Cost mode supports at most 10 matched pairs; use the report to extrapolate cost per 1,000 tasks"
        )
    if c["concurrency"] != 2 or c["batch_size"] != 2:
        raise ValueError(
            "Cost mode runs one matched pair at a time; set concurrency = batch_size = 2"
        )
    if idle >= c["ttl_seconds"]:
        raise ValueError(
            "ttl_seconds must exceed the idle gap and leave time for both tasks"
        )
    c["cost"] = {
        "idle_seconds": idle,
        "sample_interval_seconds": 0.25,
        "first_index": 1,
        "sleep_strategy": STRATEGIES[provider],
    }
    c["pricing"] = pricing
    return c


class CostS3Fixture(S3Fixture):
    # These controller reads run after shutdown, outside sandbox timings.
    connect_timeout_s = 5
    read_timeout_s = 10
    verification_timeout_s = 60


class CostRunner(Runner):
    async def cleanup_ids(self, ids, confirm_delete=()):
        if self.c["provider"] == "tensorlake":
            # Automatic suspend snapshots survive deletion of their sandbox.
            known = {ref["id"] for ref in self.e.state["snapshots"]}
            for sid in sorted(set(ids)):
                if self.e.state["owned"][sid].get("deleted"):
                    continue
                for snapshot in await self.p.client.list_sandbox_snapshots(sid):
                    if (
                        snapshot.sandbox_id == sid
                        and snapshot.snapshot_id.startswith("suspend-" + sid + "-")
                        and snapshot.snapshot_id not in known
                    ):
                        self.e.state["snapshots"].append({
                            "id": snapshot.snapshot_id, "kind": "memory",
                            "source_id": sid, "role": "automatic_suspend",
                        })
                        known.add(snapshot.snapshot_id)
            self.e.save()
        # Boat's usage endpoint disappears after deletion. Freeze its running
        # meter first, capture once, then use the existing cleanup ledger.
        if self.c["provider"] == "boat":
            folder = self.e.path / "provider-billing"
            folder.mkdir(exist_ok=True)
            for sid in sorted(set(ids)):
                owned = self.e.state["owned"][sid]
                if owned.get("deleted") or owned.get(
                    "provider_billing_capture_attempted"
                ):
                    continue
                owned["provider_billing_capture_attempted"] = now()
                self.e.save()
                receipt = {
                    "sandbox_id": sid,
                    "name": owned["name"],
                    "started_at": now(),
                }
                try:
                    state = await self.p.request("GET", "/sandboxes/" + sid)
                    receipt["state_before"] = state["sandbox"]["state"]
                    if receipt["state_before"] != "archived":
                        await self.e.mutation(
                            "billing_final_stop", lambda: self.p.pause(sid), id=sid
                        )
                    usage = await self.p.request("GET", "/sandboxes/" + sid + "/usage")
                    if usage["sandboxId"] != sid or usage["running"] is not False:
                        raise ValueError(
                            "Provider usage did not confirm this stopped sandbox"
                        )
                    receipt.update(status="captured", usage=usage)
                except Exception as exc:
                    receipt.update(
                        status="failed", error=type(exc).__name__ + ": " + str(exc)
                    )
                receipt["finished_at"] = now()
                self.e.write(folder / (sid + ".json"), receipt)
                owned["provider_billing"] = receipt
                self.e.save()
        await super().cleanup_ids(ids, confirm_delete)

    async def workload(self, sid, row, mode, expected=None, disk_expected=None):
        row["status_scope"] = "guest_steps; external S3 verification is separate"
        return await super().workload(
            sid, row, mode, expected, disk_expected, verify_external=False
        )

    def tools_archive(self):
        original = super().tools_archive()
        files = {}
        modes = {}
        with tarfile.open(fileobj=io.BytesIO(original), mode="r:gz") as archive:
            for member in archive.getmembers():
                files[member.name] = archive.extractfile(member).read()
                modes[member.name] = member.mode
        sampler = (assets() / "cost_telemetry.py").read_bytes()
        files["cost_telemetry.py"] = sampler
        files["record_resource_usage.py"] = b"from cost_telemetry import main\nmain()\n"
        files["prepared.sha256"] = "".join(
            hashlib.sha256(data).hexdigest() + "  " + name + "\n"
            for name, data in files.items()
            if name not in {"prepared.sha256", "manifest.json"}
        ).encode()
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode = len(data), modes.get(name, 0o644)
                archive.addfile(info, io.BytesIO(data))
        return output.getvalue()

    async def start_guest(self, sid):
        # Sampling starts before the app/browser service, including its setup cost.
        code = """import json
from pathlib import Path
names = ["/opt/bench/record_resource_usage.py", "/opt/bench/run_sandbox_workload.py"]
found = {name: [] for name in names}
for path in Path("/proc").glob("[0-9]*/cmdline"):
    try:
        args = path.read_bytes().decode().split("\\0")
    except (OSError, UnicodeError):
        continue
    for name in names:
        if name in args:
            found[name].append(int(path.parent.name))
print(json.dumps(found))"""
        existing = json.loads(
            await self.exec(sid, "$(command -v sudo || true) " + python(code), 30)
        )
        if any(len(pids) > 1 for pids in existing.values()):
            raise RuntimeError("Duplicate benchmark service processes found")
        recorder = existing["/opt/bench/record_resource_usage.py"]
        if recorder:
            self.e.log(
                "service_reused", id=sid, service="cost_recorder", pid=recorder[0]
            )
        else:
            pid = await self.p.start_service(
                sid,
                "python3 /opt/bench/record_resource_usage.py",
                "/var/log/bench/recorder.log",
            )
            self.e.log("service_started", id=sid, service="cost_recorder", pid=pid)
        env = {**self.s3.env, "BENCH_BIND_HOST": "127.0.0.1"}
        command = "env " + " ".join(shlex.quote(k + "=" + v) for k, v in env.items())
        command += " /opt/bench-venv/bin/python -u /opt/bench/run_sandbox_workload.py"
        guest = existing["/opt/bench/run_sandbox_workload.py"]
        if guest:
            self.e.log("service_reused", id=sid, service="guest", pid=guest[0])
        else:
            pid = await self.p.start_service(sid, command, "/var/log/bench/guest.log")
            self.e.log("service_started", id=sid, service="guest", pid=pid)
        for _ in range(30):
            try:
                await self.guest(sid, {"op": "progress"}, 10)
                return
            except Exception:
                await asyncio.sleep(0.5)
        raise TimeoutError("Guest service did not start")

    @asynccontextmanager
    async def phase(self, case, name):
        event = {"phase": name, "started_at": now(), "started": time.monotonic()}
        case["phases"].append(event)
        self.e.log("cost_phase_start", arm=case["arm"], index=case["index"], **event)
        try:
            yield event
            event["status"] = "passed"
        except BaseException as exc:
            event.update(status="failed", error=type(exc).__name__ + ": " + str(exc))
            raise
        finally:
            event.update(finished=time.monotonic(), finished_at=now())
            event["duration_s"] = event["finished"] - event["started"]
            self.e.log("cost_phase_end", arm=case["arm"], index=case["index"], **event)
            self.e.save()

    async def checkpoint(self, sid, case, label):
        async with self.phase(case, "telemetry_checkpoint") as event:
            before = time.monotonic()
            code = (
                'import sys,json;sys.path.insert(0,"/opt/bench");'
                "from cost_telemetry import checkpoint;print(json.dumps(checkpoint("
                + repr(label)
                + ")))"
            )
            sample = json.loads(
                await self.exec(sid, "$(command -v sudo || true) " + python(code), 30)
            )
            value = {
                "label": label,
                "sandbox_id": sid,
                "controller_before": before,
                "controller_after": time.monotonic(),
                "sample": sample,
            }
            case["checkpoints"].append(value)
            event["label"] = label
            return value

    async def collect(self, row, case, suffix):
        async with self.phase(case, "artifact_collection"):
            copy = {**row, "case": case["arm"] + "-" + suffix}
            copy.pop("artifact", None)
            await self.artifact(copy)
            if not copy.get("artifact"):
                raise RuntimeError("Cost telemetry archive was not collected")
            case["archives"].append(copy["artifact"])
            row["artifact"] = copy["artifact"]
            self.e.save_trial(row)

    async def pause(self, sid, row, case):
        strategy = self.c["cost"]["sleep_strategy"]
        if strategy == "native":
            async with self.phase(case, "pause") as event:
                result = await self.e.mutation(
                    "pause", lambda: self.p.pause(sid), id=sid
                )
                event["result"] = result
                if isinstance(result, dict) and result.get("snapshot"):
                    self.e.state["snapshots"].append(result["snapshot"])
            return None
        async with self.phase(case, "save_snapshot") as event:
            ref = await self.e.mutation(
                "snapshot",
                lambda: self.p.snapshot(
                    sid, strategy, f"cost-{self.run_id}-{case['index']}"
                ),
                id=sid,
            )
            ref.update(source_id=sid, disk_expected=row["saved_state"])
            self.e.state["snapshots"].append(ref)
            event["reference"] = ref
        async with self.phase(case, "stop_snapshot_source"):
            await self.cleanup_ids([sid])
            if not self.e.state["owned"][sid].get("deleted"):
                raise RuntimeError("Source shutdown not confirmed")
        return ref

    async def wake(self, sid, ref, row, case):
        async with self.phase(case, "wake") as event:
            if ref:
                name = f"sb-{self.run_id}-w-{case['index']}"
                new_id = await self.e.mutation(
                    "create", lambda: self.p.create(name, ref), name=name
                )
                self.e.state["owned"][new_id] = {"name": name, "deleted": False}
                if new_id == sid:
                    raise RuntimeError("Snapshot restore reused source ID")
                sid = new_id
            else:
                new_id = await self.e.mutation(
                    "resume", lambda: self.p.resume(sid), id=sid
                )
                if new_id != sid:
                    raise RuntimeError("Same-ID resume returned another ID")
            event["sandbox_id"] = sid
        async with self.phase(case, "wake_readiness"):
            readiness = {"t0": time.monotonic()}
            await self.terminal(sid, readiness)
            event["readiness"] = readiness
            if not self.p.resume_memory or self.c["cost"]["sleep_strategy"] == "disk":
                await self.start_guest(sid)
        return sid

    async def second_task(self, sid, row, case):
        async with self.phase(case, "task_2") as event:
            saved = row["saved_state"]
            # Both arms execute this identical workload. Disk resumes may need to
            # remount S3 or reopen Chromium; those real costs remain in the result.
            result = await self.guest(
                sid,
                {
                    "op": "setup",
                    "case": case["arm"] + "-task2",
                    "index": case["index"],
                    "run": self.run_id,
                    "marker": f"{self.run_id}-{case['arm']}-{case['index']}-task2",
                    "mode": "disk_resume",
                    "previous_marker": saved["marker"],
                    "repo_path": saved["repo_path"],
                },
                1200,
                timing=event,
            )
            event["steps"] = result["steps"]
            case["s3_checks"].append(
                {
                    "task": 2,
                    "status": "pending",
                    "observations": [],
                    "write": next(
                        s["result"] for s in result["steps"] if s["step"] == "s3_write"
                    ),
                }
            )
            case["guest_completed_tasks"] += 1

    async def case(self, arm, index):
        case = {
            "arm": arm,
            "index": index,
            "status": "running",
            "phases": [],
            "checkpoints": [],
            "archives": [],
            "completed_tasks": 0,
            "guest_completed_tasks": 0,
            "s3_checks": [],
        }
        self.e.state["cost_cases"].append(case)
        row, sid = None, None
        try:
            self.s3.ensure_valid()
            self.require_confirmed_operations()
            async with self.phase(case, "start_and_task_1"):
                row = await self.trial(arm, index)
                sid = row.get("sandbox_id")
                case["initial_trial"] = {"case": arm, "index": index}
                if row["status"] != "passed":
                    raise RuntimeError(row.get("error", "First task did not pass"))
                case["guest_completed_tasks"] = 1
                case["s3_checks"].append(
                    {
                        "task": 1,
                        "status": "pending",
                        "observations": [],
                        "write": next(
                            s["result"] for s in row["steps"] if s["step"] == "s3_write"
                        ),
                    }
                )
            arrival = time.monotonic() + self.c["cost"]["idle_seconds"]
            case["task_2_target_monotonic"] = arrival
            await self.checkpoint(sid, case, "between_tasks")
            # Collect in both arms at the same point. Its cost is explicitly
            # measured, including time spent while the sandbox is still running.
            await self.collect(row, case, "task1")
            ref = await self.pause(sid, row, case) if arm == "paused" else None
            async with self.phase(
                case, "idle_paused" if arm == "paused" else "idle_running"
            ):
                await asyncio.sleep(max(0, arrival - time.monotonic()))
            self.s3.ensure_valid()
            if arm == "paused":
                sid = await self.wake(sid, ref, row, case)
            case["final_sandbox_id"] = sid
            await self.checkpoint(sid, case, "task_2")
            await self.second_task(sid, row, case)
            await self.checkpoint(sid, case, "shutdown")
            final = {
                "case": arm + "-end",
                "index": index,
                "sandbox_id": sid,
                "status": "passed",
            }
            self.e.state["trials"].append(final)
            await self.collect(final, case, "task2")
            async with self.phase(case, "final_shutdown"):
                await self.cleanup_ids([sid])
                if not self.e.state["owned"][sid].get("deleted"):
                    raise RuntimeError("Final shutdown not confirmed")
            case["status"] = "awaiting_verification"
        except asyncio.CancelledError:
            case.update(
                status="interrupted", error="Controller stopped after a harness failure"
            )
            raise
        except Exception as exc:
            case.update(status="failed", error=type(exc).__name__ + ": " + str(exc))
            if sid and not self.e.state["owned"].get(sid, {}).get("deleted"):
                if row:
                    try:
                        await self.collect({**row, "sandbox_id": sid}, case, "failure")
                    except Exception as collection:
                        case["collection_error"] = str(collection)
                await self.cleanup_ids([sid])
        finally:
            case["finished_at"] = now()
            self.e.save()
            print(
                self.e.clean(
                    {
                        "provider": self.c["provider"],
                        **{
                            k: case[k]
                            for k in ("arm", "index", "status", "completed_tasks")
                        },
                    }
                ),
                flush=True,
            )

    async def verify_cases(self):
        for case in self.e.state["cost_cases"]:
            for check in case["s3_checks"]:
                if check["status"] == "passed":
                    continue
                started = time.monotonic()
                result = await self.s3.verify(check["write"])
                check["observations"].append(
                    {
                        "at": now(),
                        "duration_s": time.monotonic() - started,
                        "result": result,
                    }
                )
                check["status"] = "passed" if result["passed"] else "unverified"
                if check["task"] == 1:
                    trial = next(
                        r
                        for r in self.e.state["trials"]
                        if r["case"] == case["arm"] and r["index"] == case["index"]
                    )
                    trial["external_s3"] = result
                    self.e.save_trial(trial)
                case["completed_tasks"] = sum(
                    c["status"] == "passed" for c in case["s3_checks"]
                )
                self.e.save()
            if case["status"] in ("awaiting_verification", "unverified"):
                case["status"] = (
                    "passed" if case["completed_tasks"] == 2 else "unverified"
                )
            self.e.save()

    async def cleanup(self, confirm_delete=()):
        pending = any(
            check["status"] != "passed"
            for case in self.e.state["cost_cases"]
            for check in case["s3_checks"]
        )
        await super().cleanup(confirm_delete, cleanup_s3=not pending)
        if pending:
            self.e.state["s3_cleanup"] = {
                "deferred": "S3 writes retained for pending verification"
            }
            self.e.save()

    def completion_status(self):
        cases = self.e.state["cost_cases"]
        if any(
            check["status"] != "passed" for case in cases for check in case["s3_checks"]
        ):
            return "verification_pending"
        cleanup = self.e.state.get("s3_cleanup", {})
        if (
            any(not v.get("deleted") for v in self.e.state["owned"].values())
            or any(
                not r.get("deleted") and r.get("cleanup_policy") != "provider_expiry"
                for r in self.e.state["snapshots"]
            )
            or self.e.state.get("reconciliation_error")
            or any(
                o["status"] == "unconfirmed" and not o.get("reconciled_absent_at")
                for o in self.e.state["operations"]
            )
            or cleanup.get("remaining") != 0
            or cleanup.get("errors")
        ):
            return "cleanup_pending"
        expected = 2 * (self.c["count"] - self.c["cost"]["first_index"] + 1)
        return (
            "finished"
            if len(cases) == expected and all(c["status"] == "passed" for c in cases)
            else "interrupted"
        )

    async def admit(self, additional):
        if self.c["provider"] == "boat":
            quota = await self.p.request("GET", "/limits")
            self.e.log(
                "cost_quota_check",
                quota={
                    k: quota[k]
                    for k in (
                        "teamId",
                        "canStart",
                        "nextStartDollars",
                        "starts",
                        "activeSandboxes",
                        "maxActiveSandboxes",
                    )
                },
            )
            needed = additional + 1
            if (
                quota["teamId"] != os.environ["BOAT_ORG"]
                or not quota["canStart"]
                or quota["nextStartDollars"] != 0
                or any(
                    quota["starts"][period]["remaining"] < needed
                    for period in ("minute", "hour", "day")
                )
                or quota["maxActiveSandboxes"] - quota["activeSandboxes"] < additional
            ):
                raise RuntimeError("Boat included quota cannot admit this pair")
        await super().admit(additional)

    async def run_cost(self):
        self.e.state.update(
            status="running",
            cost_cases=[],
            cost_contract={
                "version": 3,
                "count": "Matched pairs; each arm runs two tasks with identical workload calls.",
                "idle": "Second task arrives idle_seconds after first task completion; pause and collection consume part of this interval.",
                "telemetry": "250 ms guest samples plus boundary checkpoints. Missing startup/shutdown samples remain unknown.",
                "cost": "Report actual observed runtime including collection overhead separately; no provider bill is inferred by the sampler.",
                "verification": "Independent S3 checks run after measured tasks and sandbox shutdown. Unverified writes are retained for verify; no workload is replayed.",
            },
        )
        monitor = asyncio.create_task(self.observe_controller())
        try:
            await self.prepare_tools()
            for index in range(self.c["cost"]["first_index"], self.c["count"] + 1):
                await self.admit(2)
                self.require_confirmed_operations()
                # Reverse order each pair to avoid consistently favoring one arm.
                arms = ["paused", "running"] if index % 2 else ["running", "paused"]
                await asyncio.gather(*(self.case(arm, index) for arm in arms))
                if any(
                    c["status"] != "awaiting_verification"
                    for c in self.e.state["cost_cases"]
                    if c["index"] == index
                ):
                    raise RuntimeError(
                        "Pair did not pass; remaining cases held for diagnosis"
                    )
                if any(
                    not item.get("deleted")
                    for sid, item in self.e.state["owned"].items()
                    if sid
                    != self.e.state["prepared_tools"]["reference"].get("source_id")
                ):
                    raise RuntimeError("Owned case resources remain; next pair held")
            self.e.state["status"] = "verifying"
            await self.verify_cases()
        except BaseException as exc:
            self.e.state.update(
                status="interrupted", error=type(exc).__name__ + ": " + str(exc)
            )
            raise
        finally:
            try:
                cleanup = asyncio.create_task(self.cleanup())
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                await cleanup
            finally:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                self.e.state["status"] = self.completion_status()
                self.e.state.update(
                    finished_at=now(), controller_observations=self.loop_observations
                )
                self.e.save()


async def execute(c, output):
    c["run_id"] = uuid.uuid4().hex[:12]
    checked = doctor(c)
    if not checked["ok"]:
        raise ValueError(json.dumps(checked))
    e = Evidence(
        Path(output) / f"{c['provider']}-{c['run_id']}",
        {
            "run_id": c["run_id"],
            "created_at": now(),
            "status": "prepared",
            "config": c,
            "controller_pid": os.getpid(),
            "operations": [],
            "owned": {},
            "snapshots": [],
            "trials": [],
            "cost_cases": [],
            "cost_contract": {"version": 3},
            "controller_hashes": {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in Path(__file__).parent.glob("*.py")
            },
            "source_hashes": {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in assets().glob("*.py")
            },
        },
    )
    fixture = CostS3Fixture(c["s3"], e)
    p = PROVIDERS[c["provider"]](c)
    try:
        e.state["image_preparation"] = await p.prepare()
        await CostRunner(c, p, e, fixture).run_cost()
    except BaseException as exc:
        e.state.setdefault("error", type(exc).__name__ + ": " + str(exc))
        if e.state["status"] == "prepared":
            e.state["status"] = "interrupted"
        raise
    finally:
        await p.close()
        e.save()
        from .cost_pricing import report

        e.write(e.path / "cost-summary.json", report(e.path))
    print("Evidence: " + str(e.path), flush=True)
    return e.state["status"]


async def verify_run(path):
    e = Evidence(path)
    if e.state.get("cost_contract", {}).get("version") != 3:
        raise ValueError("verify requires a run from the paired cost harness")
    c = e.state["config"]
    fixture = CostS3Fixture(c["s3"], e)
    p = PROVIDERS[c["provider"]](c)
    runner = CostRunner(c, p, e, fixture)
    try:
        # Drain known resources before doing controller-only reads.
        await runner.cleanup()
        await runner.verify_cases()
        await runner.cleanup()
        e.state["status"] = runner.completion_status()
    finally:
        await p.close()
        e.save()
        from .cost_pricing import report

        e.write(e.path / "cost-summary.json", report(e.path))
    print("Verification: " + e.state["status"], flush=True)
    return e.state["status"]
