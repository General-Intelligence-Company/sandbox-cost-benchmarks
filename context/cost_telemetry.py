"""Guest cost sampler. Counters are observations, never estimated usage."""

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/var/log/bench")


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def sample():
    before = time.monotonic()
    raw = {
        p: read(p)
        for p in (
            "/proc/self/cgroup",
            "/proc/stat",
            "/proc/meminfo",
            "/proc/net/dev",
            "/sys/fs/cgroup/cpu.stat",
            "/sys/fs/cgroup/cpu.max",
            "/sys/fs/cgroup/memory.current",
            "/sys/fs/cgroup/memory.max",
            "/sys/fs/cgroup/memory.peak",
            "/sys/fs/cgroup/cpuacct/cpuacct.usage",
            "/sys/fs/cgroup/memory/memory.usage_in_bytes",
        )
    }
    return {
        "at": datetime.now(timezone.utc).isoformat(),
        "guest_monotonic": before,
        "guest_boottime": time.clock_gettime(time.CLOCK_BOOTTIME),
        "clock_ticks_per_second": os.sysconf("SC_CLK_TCK"),
        "cpu_count": os.cpu_count(),
        "boot_id": read("/proc/sys/kernel/random/boot_id"),
        "raw": raw,
        "sample_duration_s": time.monotonic() - before,
        "sampler_cpu_s": time.process_time(),
    }


def checkpoint(label):
    ROOT.mkdir(parents=True, exist_ok=True)
    marker = {"phase": label}
    temporary = ROOT / "cost-phase.tmp"
    temporary.write_text(json.dumps(marker))
    temporary.replace(ROOT / "cost-phase.json")
    value = sample()
    value["phase"] = label
    return value


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    epoch = uuid.uuid4().hex
    interval = 0.25
    target = time.monotonic()
    sequence = 0
    with (ROOT / "cost-resources.jsonl").open("a", buffering=1) as stream:
        while True:
            value = sample()
            marker = read(ROOT / "cost-phase.json")
            value.update(
                epoch=epoch,
                sequence=sequence,
                phase=json.loads(marker)["phase"] if marker else "startup",
                sampling_delay_s=max(0, value["guest_monotonic"] - target),
            )
            stream.write(json.dumps(value, separators=(",", ":")) + "\n")
            sequence += 1
            target = max(target + interval, time.monotonic())
            time.sleep(max(0, target - time.monotonic()))


if __name__ == "__main__":
    main()
