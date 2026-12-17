"""Host system and container resource sampling."""
import os
import re
import shutil
import threading
import time
from pathlib import Path

_LEGACY_NAME_RE = re.compile(r"^deployer-([a-z0-9-]+?)(?:-j\d+)?$")


def _read_proc_cpu(stat_path):
    text = stat_path.read_text(encoding="utf-8")
    total = 0
    idle = 0
    cores = 0
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = [int(value) for value in line.split()[1:9]]
            if len(fields) >= 4:
                idle = fields[3] + (fields[4] if len(fields) > 4 else 0)
                total = sum(fields)
        elif re.match(r"^cpu\d+\s", line):
            cores += 1
    return total, idle, max(cores, 1)


def _read_proc_meminfo(meminfo_path):
    values = {}
    for line in meminfo_path.read_text(encoding="utf-8").splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            values[key] = int(parts[0]) * 1024
    total = values.get("MemTotal", 0)
    if not total:
        return 0, 0
    available = values.get("MemAvailable")
    if available is None:
        available = values.get("MemFree", 0) + values.get("Buffers", 0) + values.get("Cached", 0)
    used = max(0, total - available)
    return used, total


def _read_load(loadavg_path):
    if loadavg_path.is_file():
        parts = loadavg_path.read_text(encoding="utf-8").split()
        if len(parts) >= 3:
            return float(parts[0]), float(parts[1]), float(parts[2])
    if hasattr(os, "getloadavg"):
        return os.getloadavg()
    return 0.0, 0.0, 0.0


class SystemReader:
    def __init__(self, data_dir, proc_dir=Path("/proc")):
        self.data_dir = Path(data_dir)
        self.proc_dir = Path(proc_dir)
        self._lock = threading.Lock()
        self._prev_cpu = None

    def read_cpu(self):
        stat_path = self.proc_dir / "stat"
        if not stat_path.is_file():
            return 0.0, os.cpu_count() or 1
        with self._lock:
            total, idle, cores = _read_proc_cpu(stat_path)
            if self._prev_cpu is None and total > 0:
                self._prev_cpu = (total, idle)
                time.sleep(0.15)
                total, idle, cores = _read_proc_cpu(stat_path)
            prev = self._prev_cpu
            self._prev_cpu = (total, idle)
        if not prev:
            return 0.0, cores
        d_total = total - prev[0]
        d_idle = idle - prev[1]
        if d_total <= 0:
            return 0.0, cores
        pct = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
        return round(pct, 2), cores

    def read_memory(self):
        meminfo_path = self.proc_dir / "meminfo"
        if not meminfo_path.is_file():
            return 0, 0
        return _read_proc_meminfo(meminfo_path)

    def read_disk(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        total, used, _ = shutil.disk_usage(self.data_dir)
        return used, total

    def snapshot(self):
        cpu_pct, cpu_count = self.read_cpu()
        mem_used, mem_total = self.read_memory()
        disk_used, disk_total = self.read_disk()
        load1, load5, load15 = _read_load(self.proc_dir / "loadavg")
        return {
            "cpu_pct": cpu_pct,
            "cpu_count": cpu_count,
            "mem_used_bytes": mem_used,
            "mem_total_bytes": mem_total,
            "disk_used_bytes": disk_used,
            "disk_total_bytes": disk_total,
            "load1": round(load1, 2),
            "load5": round(load5, 2),
            "load15": round(load15, 2),
        }


def resolve_app_names(apps_list):
    by_container = {}
    names = set()
    for app in apps_list:
        names.add(app["name"])
        active = app.get("active")
        if active and active.get("container"):
            by_container[active["container"]] = app["name"]
    return by_container, names


def match_app_name(container, by_container, known_names):
    if container in by_container:
        return by_container[container]
    match = _LEGACY_NAME_RE.fullmatch(container or "")
    if match and match.group(1) in known_names:
        return match.group(1)
    return ""


class MetricsCollector:
    def __init__(self, metrics, apps, docker, system):
        self.metrics = metrics
        self.apps = apps
        self.docker = docker
        self.system = system

    def collect_once(self, ts=None):
        now = time.time() if ts is None else ts
        system_sample = self.system.snapshot()
        raw_containers = self.docker.all_stats() if hasattr(self.docker, "all_stats") else []
        by_container, known_names = resolve_app_names(self.apps.list())
        containers = []
        for item in raw_containers:
            name = item.get("container", "")
            if not name:
                continue
            containers.append({**item, "app_name": match_app_name(name, by_container, known_names)})
        self.metrics.record(now, system_sample, containers)
        return now, system_sample, containers
