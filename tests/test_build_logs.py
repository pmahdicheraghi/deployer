import io
import re
import shutil
import subprocess
import sys
import time

from test_storage import config


def test_command_runner_streams_lines_before_process_exits():
    from deployer.integrations.commands import CommandRunner

    seen = []

    class ObservingLog:
        def write(self, text):
            seen.append((time.monotonic(), text))
            return len(text)

        def flush(self):
            pass

    script = (
        "import sys, time\n"
        "print('first line', flush=True)\n"
        "time.sleep(0.35)\n"
        "print('second line', flush=True)\n"
    )
    start = time.monotonic()
    CommandRunner(timeout=5).run([sys.executable, "-c", script], ObservingLog(), description="stream")

    first_idx = next(i for i, (_, text) in enumerate(seen) if "first line" in text)
    second_idx = next(i for i, (_, text) in enumerate(seen) if "second line" in text)
    assert seen[second_idx][0] - seen[first_idx][0] >= 0.2
    assert seen[first_idx][0] - start < 0.3


def test_command_runner_streams_secret_split_across_64k_boundary_without_leaking():
    from deployer.integrations.commands import CommandRunner

    log = io.StringIO()
    secret = "chunk-boundary-synthetic-secret"
    # Place the secret right across the 65536-byte read boundary without any newline.
    prefix_len = 65536 - 10
    script = f"import sys; sys.stdout.write('a' * {prefix_len} + {secret!r} + 'b' * 20000)"
    CommandRunner().run([sys.executable, "-c", script], log, secrets=[secret])
    assert secret not in log.getvalue()
    assert "[redacted]" in log.getvalue()


def test_streaming_cut_never_splits_a_secret(monkeypatch):
    from deployer.integrations.commands import CommandRunner

    class Output:
        def __init__(self, chunks):
            self.chunks = list(chunks)

        def read1(self, size):
            return self.chunks.pop(0) if self.chunks else b""

        read = read1

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    secret = "straddling-synthetic-secret"
    keep = 256
    # The forced cut lands at len(pending) - keep; put the secret across it.
    first = b"a" * 65536
    filler = keep + 1 + 10
    second = b"b" * (filler - 10 - len(secret) + 5 - 1) + secret.encode() + b"c" * (keep - 5)
    writes = []

    class Log:
        def write(self, text):
            writes.append(text)

        def flush(self):
            pass

    class FakeProcess:
        returncode = 0
        pid = 0

        def __init__(self, *args, **kwargs):
            self.stdout = Output([first, second])

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(subprocess, "Popen", FakeProcess)
    CommandRunner().run(["x"], Log(), secrets=[secret])
    joined = "".join(writes)
    assert secret not in joined
    assert all(secret[:6] not in w or "[redacted]" in w for w in writes)


def test_docker_build_passes_plain_progress(tmp_path):
    from deployer.config import Settings
    from deployer.integrations.docker import Docker

    commands = []

    class Runner:
        def run(self, cmd, *args, **kwargs):
            commands.append(cmd)
            return ""

    docker = Docker(Settings(tmp_path, "apps.example.com", "a@b.com", "pw", "sec"), Runner())
    docker.build("deployer-demo:sha", tmp_path, io.StringIO())
    build = next(cmd for cmd in commands if "build" in cmd)
    idx = build.index("--progress")
    assert build[idx + 1] == "plain"


def test_deploy_records_granular_stages_timestamps_and_log_json_history(tmp_path):
    from deployer import create_app
    from deployer.config import Settings
    from test_deployment import FakeDocker, FakeRouter, FakeGit

    observed_stages = []

    class StageDocker(FakeDocker):
        def start_candidate(self, name, image, conf, log):
            observed_stages.append(("start", services["jobs"].list()[0].stage))
            super().start_candidate(name, image, conf, log)

    settings = Settings(tmp_path, "apps.example.com", "test@example.com", "password", "session-secret",
                        panel_domain="deploy.example.com", conf_dir=tmp_path / "conf")
    application = create_app(settings, dependencies={"docker": StageDocker(), "router": FakeRouter(),
                                                     "repository": FakeGit(tmp_path)})
    application.config["TESTING"] = True
    services = application.extensions["deployer"]
    app_cfg = {**config(), "method": "image", "image": "ghcr.io/org/app:v2", "registry_password": "reg-secret-pw"}
    services["apps"].create(app_cfg, deploy=True)

    original_ready = services["service"].ready

    def spy_ready(container, cfg, log=None):
        observed_stages.append(("ready", services["jobs"].list()[0].stage))
        return original_ready(container, cfg, log)

    services["service"].ready = spy_ready
    assert services["worker"].step()

    assert ("start", "starting") in observed_stages
    assert ("ready", "readiness") in observed_stages

    job = services["jobs"].for_app("demo")[0]
    assert job.state == "done"
    assert job.stage == "committed"
    assert job.started_at > 0
    assert job.finished_at >= job.started_at
    assert job.summary == "v2"

    # Simulate a leaked password in log to verify log_json redacts registry_password.
    with services["service"].log("demo") as log:
        log.write("auth failed with reg-secret-pw\n")

    client = application.test_client()
    with client.session_transaction(base_url="https://deploy.example.com") as session:
        session["auth"] = True

    data = client.get("/apps/demo/log.json", base_url="https://deploy.example.com").get_json()
    assert "reg-secret-pw" not in data["log"]
    assert "[redacted]" in data["log"]
    assert data["active_job"] is None
    assert len(data["jobs"]) == 1
    assert data["jobs"][0]["summary"] == "v2"
    assert data["jobs"][0]["finished_at"] >= data["jobs"][0]["started_at"]

    page = client.get("/apps/demo", base_url="https://deploy.example.com")
    assert page.status_code == 200
    assert 'id="overview_card"' in page.text
    assert page.text.index('id="overview_card"') < page.text.index('id="app_tabs"')
    assert 'data-tab="overview"' not in page.text
    assert 'id="progress_card"' in page.text
    assert 'id="jobs_card"' in page.text
    for tab in ("deployments", "logs", "monitoring"):
        assert f'data-tab="{tab}"' in page.text
        assert f'id="tab-{tab}"' in page.text

    summary = client.get("/apps/demo/log.json?summary=1", base_url="https://deploy.example.com").get_json()
    assert summary["status"] == "running"
    assert summary["active_job"] is None
    assert "log" not in summary and "jobs" not in summary

    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    redirect = client.post("/apps/demo/restart", data={"csrf_token": token}, base_url="https://deploy.example.com")
    assert redirect.status_code == 302
    assert redirect.headers["Location"].endswith("/apps/demo#deployments")

    # A second deploy followed by a restart must surface only the last deploy in log.json.
    assert services["worker"].step()
    services["jobs"].enqueue("demo", "deploy")
    assert services["worker"].step()
    services["jobs"].enqueue("demo", "restart")
    assert services["worker"].step()

    latest = client.get("/apps/demo/log.json", base_url="https://deploy.example.com").get_json()
    assert "Job 3: deploy" in latest["log"]
    assert "Job 1: deploy" not in latest["log"]
    assert "Job 4: restart" not in latest["log"]

    node = shutil.which("node")
    if node:
        for script in re.findall(r"<script>(.*?)</script>", page.text, re.S):
            subprocess.run([node, "--check"], input=script, text=True, encoding="utf-8", check=True)
