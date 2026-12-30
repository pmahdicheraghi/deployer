"""Dashboard routes only read state or persist jobs and configuration."""
from datetime import datetime, timedelta, timezone
import re
import shutil
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for

from . import services
from .auth import login_required
from .monitoring import downsample, parse_range
from .validation import validate
from deployer.integrations.commands import redact
from deployer.integrations.git import parse_env

bp = Blueprint("apps", __name__)

RUNTIME_LOG_MAX = 5000
# Docker emits RFC3339Nano in UTC; `since` is echoed back from a line we returned.
_SINCE_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z")
_LOG_LINE_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})) ?(.*)", re.S)
_DEPLOY_JOB_RE = re.compile(r"^Job \d+: deploy\b", re.M)
_ANY_JOB_RE = re.compile(r"^Job \d+: ", re.M)
_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")


def short_ref(value):
    return value[:8] if value and _COMMIT_SHA_RE.fullmatch(value) else (value or "")


def get_app(name):
    app = services()["apps"].get(name)
    if not app:
        abort(404)
    return app


def app_secrets(app):
    """Values that must never reach the browser, for both the saved and the running config."""
    secrets = []
    for config in (app, app.get("active") or {}):
        secrets.extend([config.get("token", ""), config.get("registry_password", ""),
                        *parse_env(config.get("env", "")).values()])
    return [value for value in secrets if value]


def presentation(app):
    active = app["active"]
    runtime = services()["docker"].inspect(active["container"]).get("Status", "missing") if active else "missing"
    # Scoped query: the dashboard polls this per app, and history holds up to 1000 jobs.
    jobs = services()["jobs"].open_for_app(app["name"])
    status = "deleting" if app["delete_requested"] else ("deploying" if any(j.kind == "deploy" and j.state == "running" for j in jobs)
        else "queued" if jobs else "failed" if app["status"] == "failed" else runtime if active else "new")
    return {**app, "live": status, "runtime": runtime, "active_domain": active.get("domain", "") if active else app.get("domain", ""),
            "sha": short_ref(active.get("sha", "")) if active else "", "deployed_at": active.get("deployed_at", 0) if active else 0}


@bp.get("/")
@login_required
def index():
    return render_template("index.html", apps=[presentation(app) for app in services()["apps"].list()],
                           base_domain=services()["settings"].base_domain)


@bp.get("/apps.json")
@login_required
def list_json():
    items = []
    for app in services()["apps"].list():
        item = presentation(app)
        deployed_at = int(item["deployed_at"] or 0)
        items.append({
            "name": item["name"],
            "active_domain": item["active_domain"],
            "domain": item["domain"],
            "has_active": bool(item["active"]),
            "is_public": item.get("is_public", True),
            "method": item["method"],
            "image": item.get("image", ""),
            "repo_full_name": item.get("repo_full_name", ""),
            "provider": item.get("provider", ""),
            "branch": item.get("branch", ""),
            "live": item["live"],
            "sha": item["sha"],
            "deployed_at": deployed_at,
            "deployed_text": timestamp(deployed_at) if deployed_at else "-",
        })
    return jsonify(apps=items, now=time.time())


def form_context(app, editing):
    settings = services()["settings"]
    networks = services()["networks"].list()
    return dict(app=app, editing=editing, base_domain=settings.base_domain,
                gh_enabled=settings.github_enabled, installations=services()["apps"].installations(),
                networks=networks, default_network=settings.network)


@bp.route("/apps/new", methods=["GET", "POST"])
@login_required
def new():
    if request.method == "POST":
        try:
            config = validate(request.form)
            services()["apps"].create(config, deploy=True)
        except ValueError as error:
            flash(str(error))
            return render_template("form.html", **form_context(request.form, False)), 400
        return redirect(url_for("apps.detail", name=config["name"]))
    settings = services()["settings"]
    return render_template("form.html", **form_context(dict(port=80, provider="github",
        method="github_app" if settings.github_enabled else "manual", is_public=True, network=settings.network,
        deploy_on_commit=True, deploy_on_tag=False,
        installation_id=request.args.get("installation_id", "")), False))


@bp.route("/apps/<name>/edit", methods=["GET", "POST"])
@login_required
def edit(name):
    app = get_app(name)
    if request.method == "POST":
        try:
            config = validate(request.form, app)
            services()["apps"].edit(name, config)
        except ValueError as error:
            flash(str(error))
            return render_template("form.html", **form_context({**app, **request.form}, True)), 400
        flash("Saved. Click Deploy to apply; the current app keeps its existing settings and route.")
        return redirect(url_for("apps.detail", name=name))
    app.setdefault("subdomain", app["name"])
    return render_template("form.html", **form_context(app, True))


@bp.get("/apps/<name>")
@login_required
def detail(name):
    app = presentation(get_app(name))
    settings = services()["settings"]
    base = f"https://{settings.panel_domain}" if settings.panel_domain else request.host_url.rstrip("/")
    webhook = f"{base}/webhook/github (shared)" if app["method"] == "github_app" else f"{base}/webhook/{name}"
    return render_template("detail.html", app=app, status=app["live"], webhook=webhook, base_domain=settings.base_domain)


@bp.post("/apps/<name>/<operation>")
@login_required
def action(name, operation):
    get_app(name)
    if operation not in {"deploy", "stop", "start", "restart", "delete"}:
        abort(404)
    payload = {}
    if operation == "delete":
        payload["delete_volume"] = request.form.get("delete_volume") in ("1", "true", "True", "on")
    try:
        services()["jobs"].enqueue(name, operation, payload=payload)
    except ValueError as error:
        abort(409, str(error))
    flash(f"{operation.capitalize()} queued.")
    if operation == "delete":
        return redirect(url_for("apps.index"))
    # Land on the Deployments tab so the queued job's progress is visible.
    return redirect(url_for("apps.detail", name=name, _anchor="deployments"))


def _serialize_job(job, secrets):
    return {
        "id": job.id,
        "kind": job.kind,
        "state": job.state,
        "stage": job.stage,
        "error": redact(job.error, secrets) if job.error else "",
        "summary": short_ref(job.summary),
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def read_last_deploy_log(path, max_bytes=100_000):
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            offset = max(0, stream.tell() - 1024 * 1024)
            stream.seek(offset)
            captured = stream.read()
            if offset:
                captured = captured.partition(b"\n")[2]
            text = captured.decode(errors="replace")
    except FileNotFoundError:
        return "(no deploys yet)"
    matches = list(_DEPLOY_JOB_RE.finditer(text))
    if matches:
        last = matches[-1]
        nxt = _ANY_JOB_RE.search(text, last.end())
        text = text[last.start():nxt.start() if nxt else None].strip("\n")
    if len(text) > max_bytes:
        tail = text[-max_bytes:]
        nl = tail.find("\n")
        text = tail[nl + 1:] if nl != -1 else tail
    return text or "(no deploys yet)"


@bp.get("/apps/<name>/log.json")
@login_required
def log_json(name):
    app = presentation(get_app(name))
    secrets = app_secrets(app)
    if request.args.get("summary") == "1":
        open_jobs = services()["jobs"].open_for_app(name)
        active = next((j for j in open_jobs if j.state == "running"), None) or next(
            (j for j in open_jobs if j.state == "pending"), None
        )
        return jsonify(
            status=app["live"],
            runtime=app["runtime"],
            error=app["error"],
            active_job=_serialize_job(active, secrets) if active else None,
            now=time.time(),
        )
    path = services()["settings"].data_dir / "logs" / f"{name}.log"
    log = read_last_deploy_log(path)
    recent_jobs = services()["jobs"].for_app(name, limit=10)
    serialized_jobs = [_serialize_job(j, secrets) for j in recent_jobs]
    active_job = next((j for j in serialized_jobs if j["state"] == "running"), None) or next(
        (j for j in serialized_jobs if j["state"] == "pending"), None
    )
    return jsonify(
        status=app["live"],
        runtime=app["runtime"],
        error=app["error"],
        log=redact(log, secrets),
        active_job=active_job,
        jobs=serialized_jobs,
        now=time.time(),
    )


@bp.get("/apps/<name>/runtime-log.json")
@login_required
def runtime_log_json(name):
    """Incremental container output for the Live logs tab.

    Polled rather than streamed: the panel runs few threads, and a held-open
    `docker logs -f` per browser tab would starve other requests.
    Docker's --since is inclusive, so the client passes how many lines it already
    has at exactly `since` and those are skipped here.
    """
    app = get_app(name)
    active = app["active"]
    if not active:
        return jsonify(container=None, state="missing", lines=[], error="", truncated=False)
    since = request.args.get("since") or None
    if since and not _SINCE_RE.fullmatch(since):
        abort(400, "Invalid since timestamp.")
    try:
        tail = min(max(int(request.args.get("tail", 200)), 1), RUNTIME_LOG_MAX)
        skip = max(int(request.args.get("skip", 0)), 0)
    except ValueError:
        abort(400, "Invalid tail or skip.")
    docker = services()["docker"]
    container = active["container"]
    state = docker.inspect(container).get("Status", "missing")
    if state == "missing":
        return jsonify(container=container, state=state, lines=[], error="", truncated=False)
    # With `since`, cap a burst between polls instead of returning everything.
    text = docker.container_logs(container, tail=RUNTIME_LOG_MAX if since else tail, since=since)
    stamps, messages, errors = [], [], []
    truncated = False
    for raw in text.split("\n"):
        raw = raw.rstrip("\r")
        if not raw:
            continue
        if raw == "[output truncated]":
            truncated = True
            continue
        match = _LOG_LINE_RE.fullmatch(raw)
        if not match:
            # Docker prefixes every container line, so anything else is CLI/daemon output.
            errors.append(raw)
            continue
        ts, message = match.groups()
        if skip and ts == since:
            skip -= 1
            continue
        stamps.append(ts)
        messages.append(message)
    # Redact messages only, after parsing: short env values (e.g. DEBUG=1) would otherwise
    # mangle the timestamps. "[redacted]" never contains a newline, so line count is preserved.
    secrets = app_secrets(app)
    messages = redact("\n".join(messages), secrets).split("\n") if messages else []
    lines = [{"ts": ts, "text": message} for ts, message in zip(stamps, messages)]
    truncated = truncated or (bool(since) and len(lines) >= RUNTIME_LOG_MAX)
    return jsonify(container=container, state=state, lines=lines,
                   error=redact("\n".join(errors), secrets)[:1000], truncated=truncated)


@bp.get("/apps/<name>/stats.json")
@login_required
def stats_json(name):
    app = get_app(name)
    svc = services()
    stats = svc["docker"].stats(app["active"]["container"]) if app["active"] and hasattr(svc["docker"], "stats") else {}
    total, used, _ = shutil.disk_usage(svc["settings"].data_dir)
    stats.update(
        disk=f"{used / 1024**3:.1f} GB / {total / 1024**3:.1f} GB",
        disk_perc=f"{used / total * 100:.1f}%",
        disk_used_bytes=used,
        disk_total_bytes=total,
    )
    range_key, window = parse_range(request.args.get("range"), default="1h")
    if request.args.get("charts") == "0":
        return jsonify(stats=stats, range=range_key)
    history = svc["metrics"].container_history(time.time() - window, app_name=name)
    return jsonify(stats=stats, history=downsample(history), range=range_key)


try:
    TEHRAN_TZ = ZoneInfo("Asia/Tehran")
except ZoneInfoNotFoundError:
    # Iran abolished DST in 2022, so IRST (+03:30) is exact if tzdata is absent in slim images.
    TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30), "IRST")


@bp.app_template_filter("timestamp")
def timestamp(value):
    return datetime.fromtimestamp(float(value), TEHRAN_TZ).strftime("%Y-%m-%d %H:%M")
