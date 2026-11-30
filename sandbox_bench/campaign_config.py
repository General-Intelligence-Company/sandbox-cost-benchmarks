"""Portable defaults and all-provider admission before any cloud mutations."""

import importlib.util
import math
import os
import shutil
import tomllib
from pathlib import Path

from .cost_experiment import STRATEGIES
from .cost_pricing import EXAMPLES, rates
from .providers import SPECS

PROVIDERS = ("boat", "tensorlake", "beam", "modal", "blaxel", "exe", "vercel")
SHAPES = {"boat": (2, 4096), "tensorlake": (.25, 1024), "beam": (1, 1024),
          "modal": (.125, 1024), "blaxel": (.25, 512), "exe": (1, 2048), "vercel": (1, 2048)}
MODULES = {"vercel": "vercel.sandbox", "tensorlake": "tensorlake", "modal": "modal",
           "blaxel": "blaxel", "beam": "beam"}


def selected_providers(all_providers, names):
    if all_providers:
        return list(PROVIDERS)
    selected = [name.strip().lower() for name in names.split(",")]
    selected = ["exe" if name == "exe.dev" else "boat" if name == "boat.dev" else name for name in selected]
    unknown = set(selected) - set(PROVIDERS)
    if unknown:
        raise ValueError("Unknown provider(s): " + ", ".join(sorted(unknown)))
    if len(selected) != len(set(selected)):
        raise ValueError("Each provider must be selected only once")
    return selected


def preflight(selected):
    errors = []
    for provider in selected:
        required = SPECS[provider].env
        if provider == "vercel":
            required = ("VERCEL_TOKEN", "VERCEL_TEAM_ID")  # Projects are created per run.
        if provider == "blaxel":
            required = (*required, "BL_ACCOUNT_ID")
        missing = [key for key in required if not os.environ.get(key, "").strip()]
        if missing:
            errors.append(provider + ": missing " + ", ".join(missing))
    # Check every selected credential first, before SDK imports or provider calls.
    if errors:
        raise ValueError("No resources created. Missing credentials/configuration:\n  " + "\n  ".join(errors))
    for provider in selected:
        module = MODULES.get(provider)
        try:
            found = module is None or importlib.util.find_spec(module) is not None
        except ModuleNotFoundError:
            found = False
        if not found:
            errors.append(f"{provider}: install this package with [{provider}] or [all]")
        if provider == "tensorlake" and shutil.which("tl") is None:
            errors.append("tensorlake: install the Tensorlake 'tl' CLI for usage collection")
    if errors:
        raise ValueError("No resources created. Missing dependencies:\n  " + "\n  ".join(errors))


def configurations(selected, pairs, idle_seconds, modal_mode, config_path=None):
    if not 1 <= pairs <= 10:
        raise ValueError("--pairs must be between 1 and 10")
    if not math.isfinite(idle_seconds) or not 1 <= idle_seconds <= 3600:
        raise ValueError("--idle-seconds must be between 1 and 3600")
    overrides = tomllib.loads(Path(config_path).read_text()) if config_path else {}
    if set(overrides) - set(PROVIDERS):
        raise ValueError("Config tables must be provider names: " + ", ".join(PROVIDERS))
    result = {}
    allowed = {"cpus", "memory_mb", "disk_mb", "image", "region", "machine_type", "pricing"}
    for provider in selected:
        modes = ("reserved", "burst") if provider == "modal" and modal_mode == "both" else (modal_mode,) if provider == "modal" else (None,)
        values = overrides.get(provider, {})
        if set(values) - allowed:
            raise ValueError(f"Unknown {provider} settings: {', '.join(sorted(set(values) - allowed))}")
        for mode in modes:
            key = provider + "-" + mode if mode else provider
            cpus, memory = SHAPES[provider]
            c = dict(provider=provider, configuration=key, cpus=cpus, memory_mb=memory,
                     disk_mb=65536 if provider == "vercel" else 20480, ttl_seconds=max(1200, int(idle_seconds)+600),
                     suite="workflow", workload="browser-only", prepared=True, count=pairs,
                     batch_size=2, concurrency=2, customer_headroom=0, organization_sandbox_limit=0,
                     image="", region="iad1" if provider == "vercel" else "us-was-1",
                     machine_type="small" if provider == "boat" else "default", modal_app="sandbox-cost",
                     lifecycles=["fresh", "resume"] if STRATEGIES[provider] == "native" else ["fresh"],
                     cost={"idle_seconds": idle_seconds, "sample_interval_seconds": .25,
                           "first_index": 1, "sleep_strategy": STRATEGIES[provider]})
            c.update({k: v for k, v in values.items() if k != "pricing"})
            if type(c["cpus"]) not in (int, float) or not math.isfinite(c["cpus"]) or c["cpus"] <= 0:
                raise ValueError(provider + ".cpus must be positive and finite")
            for field in ("memory_mb", "disk_mb"):
                if type(c[field]) is not int or c[field] <= 0:
                    raise ValueError(provider + "." + field + " must be a positive integer")
            if provider in ("exe", "beam", "vercel", "boat") and int(c["cpus"]) != c["cpus"]:
                raise ValueError(provider + " requires whole vCPUs")
            if provider == "vercel" and c["memory_mb"] != c["cpus"] * 2048:
                raise ValueError("Vercel requires 2048 MiB per vCPU")
            price = dict(EXAMPLES[provider])
            if provider == "boat":
                c["disk_mb"] = 52224
                price["instance_hour_usd"] = .018
            if provider == "exe":
                price["instance_hour_usd"] = .0525 * c["cpus"]
            if provider in ("tensorlake", "vercel"):
                # Convert the providers' decimal-GB tariffs to the calculator's GiB units.
                for field in ("memory_gib_hour_usd", "disk_gib_hour_usd"):
                    if field in price:
                        price[field] *= (2**30 / 10**9 if provider == "tensorlake" else 1.024)
            if mode == "reserved":
                c.update(modal_cpu_request=c["cpus"], modal_memory_request_mb=c["memory_mb"])
            elif mode == "burst":
                c.update(cpus=4, memory_mb=8192, modal_cpu_request=.125, modal_memory_request_mb=128)
                price.update(cpu_model="active", minimum_cpu_fraction=.03125)
            c["pricing"] = rates({**price, "as_of": "2026-11-25",
                "source": "Recorded November 2026 account rates; override pricing for your contract",
                **values.get("pricing", {})})
            result[key] = c
    return result
