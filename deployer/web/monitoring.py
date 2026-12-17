"""System and container monitoring routes."""
import time

from flask import Blueprint, jsonify, render_template, request

from deployer.deployment.monitoring import match_app_name, resolve_app_names
from . import services
from .auth import login_required

bp = Blueprint("monitoring", __name__)

RANGE_SECONDS = {"1h": 3600, "6h": 21600, "24h": 86400}


def parse_range(raw, default="24h"):
    key = (raw or default).strip().lower()
    if key not in RANGE_SECONDS:
        key = default
    return key, RANGE_SECONDS[key]


def downsample(points, max_points=480):
    if len(points) <= max_points:
        return points
    step = len(points) / max_points
    sampled = []
    for index in range(max_points):
        start = int(index * step)
        end = max(start + 1, int((index + 1) * step))
        bucket = points[start:end]
        if not bucket:
            continue
        merged = dict(bucket[-1])
        for key, value in bucket[0].items():
            if isinstance(value, (int, float)) and key != "ts":
                avg = sum(item[key] for item in bucket) / len(bucket)
                merged[key] = round(avg, 2) if isinstance(value, float) else int(round(avg))
        sampled.append(merged)
    return sampled


def _enrich_system(sample):
    mem_total = sample.get("mem_total_bytes", 0)
    mem_used = sample.get("mem_used_bytes", 0)
    disk_total = sample.get("disk_total_bytes", 0)
    disk_used = sample.get("disk_used_bytes", 0)
    return {
        **sample,
        "mem_pct": round(mem_used / mem_total * 100, 2) if mem_total > 0 else 0.0,
        "disk_pct": round(disk_used / disk_total * 100, 2) if disk_total > 0 else 0.0,
    }


@bp.get("/monitoring")
@login_required
def index():
    return render_template("monitoring.html")


@bp.get("/monitoring/data.json")
@login_required
def data_json():
    svc = services()
    metrics = svc["metrics"]
    range_key, window = parse_range(request.args.get("range"), default="24h")
    include_charts = request.args.get("charts", "1") != "0"
    now = time.time()
    since = now - window

    current_system = _enrich_system(svc["system"].snapshot())
    system_points = metrics.system_history(since) if include_charts else []

    by_container, known_names = resolve_app_names(svc["apps"].list())
    docker = svc["docker"]
    raw_containers = docker.all_stats() if hasattr(docker, "all_stats") else []
    if not raw_containers:
        raw_containers = metrics.latest_containers(since=now - 300)

    containers = []
    for item in raw_containers:
        name = item.get("container", "")
        if not name:
            continue
        app_name = item.get("app_name") or match_app_name(name, by_container, known_names)
        containers.append({**item, "app_name": app_name})
    containers.sort(key=lambda item: (item["app_name"] == "", item["app_name"], item["container"]))

    target_app = request.args.get("app", "").strip()
    target_container = request.args.get("container", "").strip()
    if not target_app and not target_container and containers:
        target_app = containers[0]["app_name"]
        target_container = containers[0]["container"]

    if include_charts:
        if target_app:
            container_points = metrics.container_history(since, app_name=target_app)
        elif target_container:
            container_points = metrics.container_history(since, container=target_container)
        else:
            container_points = []
    else:
        container_points = []

    payload = {
        "range": range_key,
        "now": now,
        "current": current_system,
        "containers": containers,
        "selected": {
            "app_name": target_app,
            "container": target_container,
        },
    }
    if include_charts:
        payload["system"] = downsample(system_points)
        payload["selected"]["history"] = downsample(container_points)
    return jsonify(payload)
