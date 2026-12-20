"""Energy sources and attribution primitives.

GitHub-hosted runners expose no hardware power counters (see probe.yml), so the
default sources are *proxies*:

- ``powermetrics-tasks`` (macOS): Apple's per-task Energy Impact model, CPU time
  and wakeups from ``powermetrics --samplers tasks --show-process-energy``.
- ``proc-proxies`` (Linux): CPU time and context switches from ``/proc``.

``rapl`` is a measured source. It is selected automatically when a readable
``/sys/class/powercap/*/energy_uj`` package domain exists, which is the case on
bare-metal x86 Linux (for example a self-hosted runner), never on hosted ones.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import plistlib
import platform

TASK_RATE_KEYS = ("energy_impact", "cputime_ms_per_s", "intr_wakeups_per_s", "idle_wakeups_per_s")


# ---------------------------------------------------------------- powermetrics

def split_plists(data: bytes) -> list[dict]:
    """powermetrics -f plist writes one plist document per sample, NUL separated."""
    samples = []
    for chunk in data.split(b"\x00"):
        chunk = chunk.strip()
        if not chunk:
            continue
        samples.append(plistlib.loads(chunk))
    return samples


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"non-numeric powermetrics value: {value!r}")
    return float(value)


def attribute_samples(samples: list[dict], pids: set[int]) -> dict:
    """Sum per-task rates over ``pids`` for every sample, then average samples.

    A sample missing the tasks list or a task missing Energy Impact makes the
    whole measurement invalid; it is never treated as zero.
    """
    if not samples:
        raise ValueError("powermetrics produced no samples")
    per_sample = []
    matched_names: dict[int, str] = {}
    per_process: dict[int, dict[str, float]] = {}
    for index, sample in enumerate(samples):
        tasks = sample.get("tasks")
        if not isinstance(tasks, list):
            raise ValueError(f"powermetrics sample {index} has no tasks")
        elapsed_ns = sample.get("elapsed_ns")
        totals = {key: 0.0 for key in TASK_RATE_KEYS}
        for task in tasks:
            pid = task.get("pid")
            if pid not in pids:
                continue
            for key in TASK_RATE_KEYS:
                if key not in task:
                    raise ValueError(f"powermetrics task {pid} has no {key}; was --show-process-energy passed?")
                totals[key] += _number(task[key])
            process_totals = per_process.setdefault(pid, {key: 0.0 for key in TASK_RATE_KEYS})
            for key in TASK_RATE_KEYS:
                process_totals[key] += _number(task[key])
            matched_names[pid] = task.get("name", "")
        totals["elapsedSeconds"] = _number(elapsed_ns) / 1e9 if elapsed_ns is not None else None
        totals["matchedTasks"] = sum(1 for task in tasks if task.get("pid") in pids)
        per_sample.append(totals)
    if not any(sample["matchedTasks"] for sample in per_sample):
        raise ValueError("no powermetrics task matched the editor process tree")
    count = len(per_sample)
    mean = {key: sum(sample[key] for sample in per_sample) / count for key in TASK_RATE_KEYS}
    elapsed = sum(sample["elapsedSeconds"] or 0 for sample in per_sample)
    return {
        "samples": count,
        "sampledSeconds": elapsed,
        "energyImpact": mean["energy_impact"],
        "cpuPercent": mean["cputime_ms_per_s"] / 10,
        "wakeupsPerSecond": mean["intr_wakeups_per_s"] + mean["idle_wakeups_per_s"],
        "interruptWakeupsPerSecond": mean["intr_wakeups_per_s"],
        "idleWakeupsPerSecond": mean["idle_wakeups_per_s"],
        "perSample": per_sample,
        "matchedProcesses": {str(pid): name for pid, name in sorted(matched_names.items())},
        # Means over all samples, so the processes add up to the totals above.
        "perProcess": {str(pid): _rates(per_process[pid], count) for pid in sorted(per_process)},
    }


def _rates(totals: dict[str, float], count: int) -> dict[str, float]:
    return {
        "energyImpact": totals["energy_impact"] / count,
        "cpuPercent": totals["cputime_ms_per_s"] / count / 10,
        "wakeupsPerSecond": (totals["intr_wakeups_per_s"] + totals["idle_wakeups_per_s"]) / count,
    }


def process_role(args: str) -> str:
    """Chromium process role from its command line: ``main``, ``renderer``, ``gpu-process``, ``utility:<sub type>``."""
    role = "main"
    sub_type = ""
    for argument in args.split():
        if argument.startswith("--type="):
            role = argument.removeprefix("--type=")
        elif argument.startswith("--utility-sub-type="):
            sub_type = argument.removeprefix("--utility-sub-type=")
    return f"{role}:{sub_type}" if role == "utility" and sub_type else role


# ---------------------------------------------------------------- process tree

def parse_ps(text: str) -> list[tuple[int, int, str]]:
    """Parse ``ps -A -o pid=,ppid=,comm=`` (comm may contain spaces)."""
    rows = []
    for line in text.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) < 2:
            continue
        rows.append((int(fields[0]), int(fields[1]), fields[2] if len(fields) > 2 else ""))
    return rows


def editor_processes(rows: list[tuple[int, int, str]], root_pid: int, app_path: str | None) -> dict[int, str]:
    """Descendants of ``root_pid`` plus any process whose executable lives in the app bundle.

    The bundle-path rule catches helpers that launchd starts on the app's
    behalf (XPC services), which are not descendants of the launched process.
    """
    children: dict[int, list[int]] = {}
    names = {}
    for pid, ppid, command in rows:
        children.setdefault(ppid, []).append(pid)
        names[pid] = command
    result = {}
    stack = [root_pid] if root_pid in names else []
    while stack:
        pid = stack.pop()
        if pid in result:
            continue
        result[pid] = names.get(pid, "")
        stack.extend(children.get(pid, []))
    if app_path:
        prefix = app_path.rstrip("/") + "/"
        for pid, command in names.items():
            if command.startswith(prefix):
                result.setdefault(pid, command)
    return result


# ---------------------------------------------------------------- RAPL (measured)

@dataclass(frozen=True)
class RaplDomain:
    path: Path
    name: str
    max_range_uj: int


def rapl_domains(root: str | Path = "/sys/class/powercap") -> list[RaplDomain]:
    """Readable top-level package domains (intel-rapl:N), excluding subzones."""
    domains = []
    base = Path(root)
    if not base.is_dir():
        return domains
    for zone in sorted(base.iterdir()):
        if zone.name.count(":") != 1:
            continue
        energy = zone / "energy_uj"
        try:
            int(energy.read_text())
            max_range = int((zone / "max_energy_range_uj").read_text())
            name = (zone / "name").read_text().strip()
        except (OSError, ValueError):
            continue
        domains.append(RaplDomain(energy, name, max_range))
    return domains


def rapl_delta_uj(before: int, after: int, max_range_uj: int) -> int:
    """Energy between two counter reads, allowing for one wraparound."""
    if before < 0 or after < 0 or max_range_uj <= 0 or before > max_range_uj or after > max_range_uj:
        raise ValueError("invalid RAPL counter")
    return after - before if after >= before else max_range_uj - before + after


# ---------------------------------------------------------------- Linux proxies

def proc_status_switches(text: str) -> tuple[int, int]:
    values = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key in {"voluntary_ctxt_switches", "nonvoluntary_ctxt_switches"}:
            values[key] = int(value.strip())
    if len(values) != 2:
        raise ValueError("status has no context switch counters")
    return values["voluntary_ctxt_switches"], values["nonvoluntary_ctxt_switches"]


def detect_source(system: str | None = None, powercap_root: str | Path = "/sys/class/powercap") -> str:
    system = system or platform.system()
    if system == "Linux" and rapl_domains(powercap_root):
        return "rapl"
    if system == "Darwin":
        return "powermetrics-tasks"
    if system == "Linux":
        return "proc-proxies"
    raise ValueError(f"unsupported platform: {system}")
