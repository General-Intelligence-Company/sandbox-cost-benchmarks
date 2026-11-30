"""Read provider usage without launching work; retain attributable raw receipts."""

import asyncio
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .cost_pricing import report as estimate, timestamp
from .providers import Exe
from .runner import Evidence, now


async def command(*args):
    process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 120)
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise
    if process.returncode:
        raise RuntimeError(stderr.decode()[-2000:])
    return json.loads(stdout)


def window(start):
    first = datetime.fromisoformat(start.replace("Z", "+00:00"))
    # Include the provider's billing-day boundaries, then filter by owned IDs.
    return ((first - timedelta(days=1)).date().isoformat() + "T00:00:00Z",
            (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat() + "T00:00:00Z")


async def vercel_rows(scopes, start):
    first, last = window(start)
    async with httpx.AsyncClient(timeout=90) as client:
        response = await client.get("https://api.vercel.com/v1/billing/charges",
            headers={"Authorization": "Bearer " + os.environ["VERCEL_TOKEN"]},
            params={"teamId": os.environ["VERCEL_TEAM_ID"], "from": first, "to": last})
        response.raise_for_status()
    ids = {scope["id"] for scope in scopes.values()}
    return [row for line in response.text.splitlines() if line.strip()
            for row in [json.loads(line)]
            if row.get("Tags", {}).get("ProjectId") in ids and row.get("ServiceCategory") == "Sandbox"]


def vercel_totals(rows, project):
    selected = [row for row in rows if row["Tags"]["ProjectId"] == project]
    totals = {}
    for row in selected:
        item = totals.setdefault(row["ServiceName"], {"usage_usd": 0., "net_usd": 0., "quantity": 0.})
        for field, source in (("usage_usd", "EffectiveCost"), ("net_usd", "BilledCost"), ("quantity", "ConsumedQuantity")):
            item[field] += float(row[source])
    return totals


def creations(totals):
    return sum(item["quantity"] for key, item in totals.items() if "Creation" in key)


async def vercel_baseline(config, parent, folder):
    """Only subtract an observed preparation bill, never a guessed preparation cost."""
    deadline = time.monotonic() + parent.state["billing_wait_seconds"]
    previous = None
    while True:
        try:
            rows = await vercel_rows(config["billing_scopes"], parent.state["created_at"])
            totals = {arm: vercel_totals(rows, scope["id"]) for arm, scope in config["billing_scopes"].items()}
            ready = all(abs(creations(value) - 1) < 1e-6 and any("Memory" in k for k in value)
                        and any("CPU" in k for k in value) for value in totals.values())
            result = {"at": now(), "status": "captured" if ready and totals == previous else "pending",
                      "rows": rows, "totals": totals}
            previous = totals
        except Exception as exc:
            result = {"at": now(), "status": "pending", "error": str(exc)}
        parent.write(folder / "preparation-billing.json", result)
        if result["status"] == "captured" or time.monotonic() >= deadline:
            return result
        await asyncio.sleep(min(30, max(0, deadline - time.monotonic())))


async def blaxel_rows(start, names):
    params = {"startTime": start, "endTime": now(), "groupBy": "resource_name,billing_dimension",
              "limit": 100, "resolution": "hourly"}
    rows, cursors = [], set()
    async with httpx.AsyncClient(timeout=60) as client:
        while True:
            response = await client.get(f"https://api.blaxel.ai/v0/accounts/{os.environ['BL_ACCOUNT_ID']}/metrics",
                headers={"Authorization": "Bearer " + os.environ["BL_API_KEY"],
                         "X-Blaxel-Workspace": os.environ["BL_WORKSPACE"]}, params=params)
            response.raise_for_status()
            data = response.json()
            rows.extend(row for row in data["data"] if row.get("resourceName") in names)
            if not data.get("meta", {}).get("hasMore"):
                return rows
            cursor = data["meta"]["nextCursor"]
            if not cursor or cursor in cursors:
                raise RuntimeError("Billing API repeated its pagination cursor")
            cursors.add(cursor)
            params["cursor"] = cursor


def arm_result(covered, usage=None, net=None, **extra):
    return {"status": "recorded" if covered else "pending", "usage_usd": usage if covered else None,
            "net_usd": net if covered else None, "recorded_partial_usd": usage, **extra}


async def capture(parent, key, beam_csv=None):
    job = parent.state["jobs"][key]
    if not job.get("run"):
        return
    path = parent.path / job["run"]
    state = Evidence.read_state(path)
    computed = estimate(path)
    provider = job["provider"]
    ids = {arm: {sid for case in computed["cases"] if case["arm"] == arm for sid in case["sandbox_ids"]}
           for arm in ("paused", "running")}
    names = {arm: {state["owned"][sid]["name"] for sid in values} for arm, values in ids.items()}
    all_ids = set().union(*ids.values())
    all_names = set().union(*names.values())
    receipt = {"at": now(), "provider": provider, "arms": {}, "rows": [],
               "basis": "Provider-recorded usage before account credits; not a paid invoice"}
    start = parent.state["created_at"]
    if provider == "boat":
        receipt["rows"] = computed["billing"]["records"]
        for arm, values in ids.items():
            found = {row["resource_id"]: row for row in receipt["rows"] if row["resource_id"] in values}
            receipt["arms"][arm] = arm_result(bool(values) and values <= found.keys(),
                sum(row["usage_usd"] for row in found.values()))
    elif provider == "modal":
        first, last = window(start)
        data = await command(sys.executable, "-m", "modal", "billing", "report", "--start", first[:10],
                             "--end", last[:10], "--resolution", "h", "--show-resources", "--json")
        scopes = state["image_preparation"]["billing_scopes"]
        app_ids = {scope["app_id"] for scope in scopes.values()}
        receipt["rows"] = [row for row in data if row["object_id"] in app_ids]
        for arm in ids:
            found = [row for row in receipt["rows"] if row["object_id"] == scopes[arm]["app_id"]]
            # The CLI has no settled watermark. Keep its current usage explicitly provisional.
            receipt["arms"][arm] = arm_result(bool(found), sum(float(row["cost"]) for row in found))
            if found:
                receipt["arms"][arm]["status"] = "provisional"
    elif provider == "tensorlake":
        data = await command("tl", "usage", "sandboxes", "--from", start, "--to", now(), "--output", "json")
        receipt["rows"] = [row for row in data["sandboxes"] if row["sandboxId"] in all_ids]
        for arm, values in ids.items():
            found = [row for row in receipt["rows"] if row["sandboxId"] in values]
            receipt["arms"][arm] = arm_result(False,
                sum(float(row["attributedAmountMinor"]) / 100 for row in found),
                reason="API returns whole-cent current-price estimates, not unrounded billed charges",
                resource_usage=[{"id": row["sandboxId"], "resources": row["resources"]} for row in found])
    elif provider == "exe":
        p = Exe(job["config"])
        try:
            data = json.loads(await p.api("team usage --json"))
        finally:
            await p.close()
        pools = data["pools"]
        receipt["rows"] = [row for row in pools["pools"] if row["name"] in all_names]
        receipt["rolled_up_through"] = pools.get("rolledUpThrough")
        settled = pools.get("rolledUpThrough") and timestamp(pools["rolledUpThrough"]) >= timestamp(state["finished_at"])
        for arm, values in names.items():
            found = [row for row in receipt["rows"] if row["name"] in values]
            receipt["arms"][arm] = arm_result(bool(settled and values and values <= {r["name"] for r in found}),
                sum(float(row["grossCents"]) / 100 for row in found))
    elif provider == "blaxel":
        receipt["rows"] = await blaxel_rows(start, all_names)
        for arm, values in names.items():
            found = [row for row in receipt["rows"] if row["resourceName"] in values]
            receipt["arms"][arm] = arm_result(bool(values and values <= {r["resourceName"] for r in found}),
                sum(float(row["summary"]["cost"]) for row in found))
            if receipt["arms"][arm]["status"] == "recorded":
                receipt["arms"][arm]["status"] = "provisional"
    elif provider == "beam":
        if beam_csv:
            with Path(beam_csv).open(newline="") as stream:
                receipt["rows"] = [row for row in csv.DictReader(stream) if row.get("name") in {"vm/" + sid for sid in all_ids}]
        for arm, values in ids.items():
            found = [row for row in receipt["rows"] if row["name"] in {"vm/" + sid for sid in values}]
            receipt["arms"][arm] = arm_result(bool(values and {"vm/" + sid for sid in values} <= {r["name"] for r in found}),
                sum(float(row["cost_usd"]) for row in found), sum(float(row["charged_usd"]) for row in found),
                source="Beam dashboard CSV" if beam_csv else "Beam dashboard CSV required")
    elif provider == "vercel":
        scopes = job["config"]["billing_scopes"]
        receipt["rows"] = await vercel_rows(scopes, start)
        baseline = job.get("billing_baseline", {})
        for arm, scope in scopes.items():
            totals = vercel_totals(receipt["rows"], scope["id"])
            expected = 1 + len(ids[arm]) + sum(op["kind"] == "resume" and op["status"] == "returned"
                and op.get("id") in ids[arm] for op in state["operations"])
            base = baseline.get("totals", {}).get(arm, {})
            ready = baseline.get("status") == "captured" and abs(creations(totals) - expected) < 1e-6
            components = {name: {field: value[field] - base.get(name, {}).get(field, 0)
                          for field in ("usage_usd", "net_usd", "quantity")} for name, value in totals.items()}
            ready = ready and all(item["usage_usd"] >= -1e-9 for item in components.values())
            receipt["arms"][arm] = arm_result(ready, sum(row["usage_usd"] for row in components.values()),
                sum(row["net_usd"] for row in components.values()),
                project_totals=totals, preparation_baseline=base, components=components,
                expected_creations=expected, observed_creations=creations(totals),
                reason="Task costs require a captured preparation baseline and creation coverage")
            if ready:
                receipt["arms"][arm]["status"] = "provisional"
    directory = parent.path / key / "billing"
    directory.mkdir(exist_ok=True, parents=True)
    filename = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ.json")
    parent.write(directory / filename, receipt)
    job["billing"] = str((directory / filename).relative_to(parent.path))
    job.pop("billing_error", None)
    parent.save()
    return receipt


async def refresh(path, beam_csv=None):
    parent = Evidence(path)
    try:
        async def one(key):
            try:
                await capture(parent, key, beam_csv)
            except Exception as exc:
                parent.state["jobs"][key]["billing_error"] = type(exc).__name__ + ": " + str(exc)
                parent.save()
        await asyncio.gather(*(one(key) for key in parent.state["jobs"]))
    finally:
        parent.lock.close()
