"""Prepare reusable tools, run provider jobs concurrently, and preserve evidence."""

import asyncio
import copy
from pathlib import Path
import os
import uuid

import httpx

from .browser_experiment import BrowserCostRunner, execute
from .browser_scopes import IsolatedModal, IsolatedVercel, ProjectVercel, SharedPreparedRunner
from .providers import PROVIDERS
from .runner import Evidence, now


async def create_projects(config, ledger):
    team = os.environ["VERCEL_TEAM_ID"]
    scopes = {}
    ledger.state["projects"] = scopes
    async with httpx.AsyncClient(base_url="https://api.vercel.com", timeout=60,
            headers={"Authorization": "Bearer " + os.environ["VERCEL_TOKEN"]}) as client:
        for arm in ("paused", "running"):
            name = f"sb-cost-{ledger.state['run_id']}-{arm}"
            async def create(name=name):
                r = await client.post("/v11/projects", params={"teamId": team},
                    json={"name": name, "framework": None, "sandbox": {"region": config["region"]}})
                r.raise_for_status()
                data = r.json()
                if data["accountId"] != team:
                    raise RuntimeError("Project was created in the wrong team")
                return {"id": data["id"], "name": data["name"], "team_id": team}
            scopes[arm] = await ledger.mutation("create_project", create, name=name)
            ledger.save()
    return scopes


async def prepare(config, folder, provider_class):
    c = copy.deepcopy(config)
    c["run_id"] = uuid.uuid4().hex[:12]
    # Package installation is separate from the constrained measured task.
    if c["provider"] != "boat":
        c.update(cpus=4, memory_mb=8192)
    c.pop("modal_cpu_request", None)
    c.pop("modal_memory_request_mb", None)
    e = Evidence(folder, {"run_id": c["run_id"], "created_at": now(), "status": "preparing",
        "config": c, "operations": [], "owned": {}, "snapshots": [], "trials": [],
        "cost_cases": [], "controller_pid": os.getpid()})
    e.save()
    p = provider_class(c)
    runner = BrowserCostRunner(c, p, e)
    try:
        e.state["image_preparation"] = await p.prepare()
        await runner.prepare_tools()
        ref = e.state["prepared_tools"]["reference"]
        sid = ref["source_id"]
        if ref.get("retains_source"):
            # exe.dev clones the stopped source VM itself; it must survive all cases.
            if await p.snapshot_absent(ref):
                raise RuntimeError("Prepared clone source is absent")
        elif c["provider"] == "vercel":
            box = await p.handle(sid)
            async def release():
                await box.destroy(delete_orphan_snapshots=False)
            await e.mutation("delete_preserve_snapshot", release, id=sid)
            if not await p.absent(sid) or await p.snapshot_absent(ref):
                raise RuntimeError("Prepared Vercel snapshot did not survive source deletion")
            e.state["owned"][sid].update(deleted=True, verified_at=now())
        elif not e.state["owned"][sid].get("deleted"):
            await runner.cleanup_ids([sid])
            if not e.state["owned"][sid].get("deleted"):
                raise RuntimeError("Preparation source cleanup not confirmed")
        e.state["status"] = "ready"
        e.save()
        return e, p, runner
    except BaseException:
        try:
            await runner.cleanup()
        finally:
            await p.close()
            e.state["status"] = runner.completion_status()
            e.save()
            e.lock.close()
        raise


async def run_provider(key, original, parent):
    from .billing import capture, vercel_baseline

    c = copy.deepcopy(original)
    c["modal_app"] = f"sb-cost-{parent.state['run_id']}-{key}"
    folder = parent.path / key
    job = {"configuration": key, "provider": c["provider"], "status": "preparing",
           "started_at": now(), "preparation": [], "config": c}
    parent.state["jobs"][key] = job
    parent.save()
    owned_preparations = []
    try:
        if c["provider"] == "vercel":
            project_ledger = Evidence(folder / "projects", {"run_id": uuid.uuid4().hex[:12],
                "operations": [], "owned": {}, "snapshots": [], "trials": []})
            project_ledger.save()
            c["billing_scopes"] = await create_projects(c, project_ledger)
            c["prepared_refs"] = {}
            for arm, scope in c["billing_scopes"].items():
                job["preparation"].append(str((folder / "preparation" / arm).relative_to(parent.path)))
                parent.save()
                item = await prepare(c, folder / "preparation" / arm,
                                     lambda cfg, pid=scope["id"]: ProjectVercel(cfg, pid))
                owned_preparations.append(item)
                c["prepared_refs"][arm] = {**item[0].state["prepared_tools"]["reference"], "billing_scope": arm}
            c["external_prepared_tools"] = {"reference": c["prepared_refs"]["paused"]}
            job["billing_baseline"] = await vercel_baseline(c, parent, folder)
            project_ledger.lock.close()
            provider_class = IsolatedVercel
        else:
            job["preparation"].append(str((folder / "preparation" / "shared").relative_to(parent.path)))
            parent.save()
            item = await prepare(c, folder / "preparation" / "shared", PROVIDERS[c["provider"]])
            owned_preparations.append(item)
            ref = item[0].state["prepared_tools"]["reference"]
            c["external_prepared_tools"] = {"reference": ref, "cold_install_in_measured_cases": False}
            if c["provider"] in ("modal", "boat", "blaxel"):
                c["image"] = ref["id"]
            else:
                c["prepared_ref"] = ref
            provider_class = IsolatedModal if c["provider"] == "modal" else None
        job.update(status="running", config=c)
        parent.save()
        path = await execute(c, folder / "runs", provider_class, SharedPreparedRunner)
        job["run"] = str(Path(path).relative_to(parent.path))
        job["status"] = Evidence.read_state(path)["status"]
    except BaseException as exc:
        job.update(status="failed", error=type(exc).__name__ + ": " + str(exc))
        runs = list((folder / "runs").glob("*/run.json"))
        if runs:
            job["run"] = str(runs[0].parent.relative_to(parent.path))
        if isinstance(exc, asyncio.CancelledError):
            raise
    finally:
        for evidence, provider, runner in reversed(owned_preparations):
            try:
                await asyncio.shield(runner.cleanup())
                evidence.state["status"] = "cleanup_pending" if runner.completion_status() == "cleanup_pending" else "cleaned"
                evidence.save()
                if evidence.state["status"] == "cleanup_pending":
                    job["cleanup_pending"] = True
            except Exception as exc:
                job["cleanup_pending"] = True
                job.setdefault("cleanup_errors", []).append(str(exc))
            finally:
                await provider.close()
                evidence.lock.close()
        for relative in job["preparation"]:
            if (parent.path / relative / "run.json").exists():
                prep = Evidence.read_state(parent.path / relative)
                if any(not row.get("deleted") for row in prep["owned"].values()) or prep.get("status") == "cleanup_pending":
                    job["cleanup_pending"] = True
        if c["provider"] == "vercel":
            job["retained_billing_projects"] = c.get("billing_scopes", {})
        job["finished_at"] = now()
        parent.save()
        if job.get("run"):
            try:
                await capture(parent, key)
            except Exception as exc:
                job["billing_error"] = type(exc).__name__ + ": " + str(exc)
                parent.save()
        print(f"{key}: {job['status']}" + ("; cleanup pending" if job.get("cleanup_pending") else ""), flush=True)


async def run(configs, output, billing_wait):
    parent = Evidence(output, {"run_id": uuid.uuid4().hex[:12], "created_at": now(),
        "status": "running", "jobs": {}, "operations": [], "owned": {}, "snapshots": [],
        "trials": [], "billing_wait_seconds": billing_wait})
    parent.save()
    try:
        await asyncio.gather(*(run_provider(key, c, parent) for key, c in configs.items()))
    finally:
        parent.state.update(status="finished" if all(j["status"] == "finished" and not j.get("cleanup_pending")
            for j in parent.state["jobs"].values()) else "incomplete", finished_at=now())
        parent.save()
        from .campaign_report import report
        report(parent.path)
        parent.lock.close()
    return parent.state


async def cleanup(path, projects=False):
    """Reconcile exact owned resources, without resuming or replacing any cases."""
    from .providers import Modal

    parent = Evidence(path)
    try:
        for key, job in parent.state["jobs"].items():
            pending = False
            ledgers = ([job["run"]] if job.get("run") else []) + job.get("preparation", [])
            # A crash may precede the campaign checkpoint that records the run path.
            ledgers += [str(p.parent.relative_to(parent.path)) for p in (parent.path / key / "runs").glob("*/run.json")]
            for relative in dict.fromkeys(ledgers):
                if not (parent.path / relative / "run.json").exists():
                    continue
                evidence = Evidence(parent.path / relative)
                c = evidence.state["config"]
                if c["provider"] == "vercel":
                    p = IsolatedVercel(c) if "cost_contract" in evidence.state else ProjectVercel(c, job["config"]["billing_scopes"][Path(relative).name]["id"])
                    if isinstance(p, IsolatedVercel):
                        # Deleted sandboxes no longer appear in inventory. Their
                        # persisted creation names still identify the owning project.
                        prefix = "sb-" + c["run_id"] + "-"
                        for sid, owned in evidence.state["owned"].items():
                            name = owned["name"]
                            if not name.startswith(prefix):
                                raise ValueError("Unexpected owned sandbox name: " + name)
                            p.routes[sid] = {"p": "paused", "w": "paused", "r": "running"}[name[len(prefix):].split("-")[0]]
                elif c["provider"] == "modal" and "cost_contract" in evidence.state:
                    p = IsolatedModal(c)
                    p.scopes = {}
                    for scope, info in evidence.state["image_preparation"]["billing_scopes"].items():
                        instance = Modal(c)
                        instance.app = await instance.modal.App.lookup.aio(info["app_name"], create_if_missing=False)
                        p.scopes[scope] = instance
                    p.app = p.scopes["preparation"].app
                else:
                    p = PROVIDERS[c["provider"]](c)
                    if c["provider"] == "modal":
                        p.app = await p.modal.App.lookup.aio(c["modal_app"], create_if_missing=False)
                runner = BrowserCostRunner(c, p, evidence)
                try:
                    await runner.cleanup()
                    evidence.state["status"] = runner.completion_status()
                    if "cost_contract" not in evidence.state and evidence.state["status"] != "cleanup_pending":
                        evidence.state["status"] = "cleaned"
                    pending |= evidence.state["status"] == "cleanup_pending"
                    evidence.save()
                finally:
                    await p.close()
                    evidence.lock.close()
            job["cleanup_pending"] = pending
            ledger_path = parent.path / key / "projects"
            if projects and not pending and (ledger_path / "run.json").exists():
                ledger = Evidence(ledger_path)
                try:
                    scopes = list(ledger.state.get("projects", {}).values())
                    scopes += [op["result"] for op in ledger.state["operations"] if op["kind"] == "create_project" and op["status"] == "returned"]
                    async with httpx.AsyncClient(base_url="https://api.vercel.com", timeout=60,
                            headers={"Authorization": "Bearer " + os.environ["VERCEL_TOKEN"]}) as client:
                        for scope in {s["id"]: s for s in scopes}.values():
                            url = "/v9/projects/" + scope["id"]
                            params = {"teamId": scope["team_id"]}
                            observed = await client.get(url, params=params)
                            if observed.status_code == 404:
                                continue
                            observed.raise_for_status()
                            prior = [op for op in ledger.state["operations"] if op["kind"] == "delete_project" and op.get("id") == scope["id"]]
                            if prior:
                                raise RuntimeError("Project deletion already submitted; verify its outcome before another delete")
                            async def remove():
                                response = await client.delete(url, params=params)
                                response.raise_for_status()
                            await ledger.mutation("delete_project", remove, id=scope["id"])
                            if (await client.get(url, params=params)).status_code != 404:
                                raise RuntimeError("Project deletion not independently confirmed")
                    job["retained_billing_projects"] = {}
                    ledger.save()
                finally:
                    ledger.lock.close()
            parent.save()
    finally:
        parent.lock.close()
    return not any(job.get("cleanup_pending") for job in parent.state["jobs"].values())
