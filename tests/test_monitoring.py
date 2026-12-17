import json
import time

from test_storage import config


def test_docker_stats_parsing_and_all_stats(tmp_path):
    from deployer.config import Settings
    from deployer.integrations.docker import Docker, parse_bytes

    assert parse_bytes("512B") == 512
    assert parse_bytes("1.5KiB") == 1536
    assert parse_bytes("2.0kB") == 2000
    assert parse_bytes("10MiB") == 10 * 1024 * 1024
    assert parse_bytes("1.5GiB") == int(1.5 * 1024**3)
    assert parse_bytes("--") == 0

    class FakeRunner:
        def run(self, cmd, log=None, **kwargs):
            if "stats" in cmd and cmd[-1] == "deployer-demo-j1":
                return json.dumps({
                    "Name": "deployer-demo-j1",
                    "CPUPerc": "12.50%",
                    "MemUsage": "128MiB / 2GiB",
                    "MemPerc": "6.25%",
                    "NetIO": "1.5MB / 500kB",
                    "BlockIO": "4MiB / 1MiB",
                    "PIDs": "7",
                })
            if "stats" in cmd:
                return "\n".join([
                    json.dumps({
                        "Name": "deployer-demo-j1",
                        "CPUPerc": "12.50%",
                        "MemUsage": "128MiB / 2GiB",
                        "MemPerc": "6.25%",
                        "NetIO": "1.5MB / 500kB",
                        "BlockIO": "4MiB / 1MiB",
                        "PIDs": "7",
                    }),
                    json.dumps({
                        "Name": "nginx",
                        "CPUPerc": "0.50%",
                        "MemUsage": "16MiB / 2GiB",
                        "MemPerc": "0.78%",
                        "NetIO": "10MB / 20MB",
                        "BlockIO": "0B / 0B",
                        "PIDs": "2",
                    }),
                ])
            return ""

    docker = Docker(Settings(tmp_path, "apps.example.com", "a@b.com", "pw", "sec"), FakeRunner())
    one = docker.stats("deployer-demo-j1")
    assert one["cpu"] == "12.50%"
    assert one["cpu_pct"] == 12.5
    assert one["mem_used_bytes"] == 128 * 1024 * 1024
    assert one["mem_limit_bytes"] == 2 * 1024**3
    assert one["net_rx_bytes"] == 1_500_000
    assert one["net_tx_bytes"] == 500_000
    assert one["pids"] == 7

    all_items = docker.all_stats()
    assert [item["container"] for item in all_items] == ["deployer-demo-j1", "nginx"]
    assert all_items[1]["block_read_bytes"] == 0


def test_system_reader_parses_proc_files_and_handles_missing_proc(tmp_path):
    from deployer.deployment.monitoring import SystemReader

    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "stat").write_text(
        "cpu  100 0 50 850 0 0 0 0 0 0\n"
        "cpu0 50 0 25 425 0 0 0 0 0 0\n"
        "cpu1 50 0 25 425 0 0 0 0 0 0\n"
    )
    (proc / "meminfo").write_text(
        "MemTotal:        4000000 kB\n"
        "MemFree:          500000 kB\n"
        "MemAvailable:    1000000 kB\n"
    )
    (proc / "loadavg").write_text("0.42 0.31 0.25 1/120 456\n")

    reader = SystemReader(tmp_path / "data", proc_dir=proc)
    snap1 = reader.snapshot()
    assert snap1["cpu_count"] == 2
    assert snap1["mem_total_bytes"] == 4000000 * 1024
    assert snap1["mem_used_bytes"] == 3000000 * 1024
    assert snap1["load1"] == 0.42
    assert snap1["disk_total_bytes"] > 0

    (proc / "stat").write_text(
        "cpu  150 0 100 950 0 0 0 0 0 0\n"
        "cpu0 75 0 50 475 0 0 0 0 0 0\n"
        "cpu1 75 0 50 475 0 0 0 0 0 0\n"
    )
    snap2 = reader.snapshot()
    assert snap2["cpu_pct"] == 50.0

    missing_reader = SystemReader(tmp_path / "data", proc_dir=tmp_path / "no-proc")
    fallback = missing_reader.snapshot()
    assert fallback["cpu_pct"] == 0.0
    assert fallback["mem_total_bytes"] == 0
    assert fallback["disk_total_bytes"] > 0


def test_metrics_store_history_rates_pruning_and_redeploy(tmp_path):
    from deployer.storage.database import Database
    from deployer.storage.metrics import MetricsStore

    db = Database(tmp_path)
    store = MetricsStore(db, retention_seconds=86400)

    base = 1_700_000_000.0
    sys_sample = {
        "cpu_pct": 25.0, "cpu_count": 4,
        "mem_used_bytes": 2 * 1024**3, "mem_total_bytes": 8 * 1024**3,
        "disk_used_bytes": 10 * 1024**3, "disk_total_bytes": 100 * 1024**3,
        "load1": 0.5, "load5": 0.4, "load15": 0.3,
    }
    store.record(base - 90000, sys_sample, [
        {"container": "deployer-demo-j1", "app_name": "demo", "cpu_pct": 1.0,
         "mem_used_bytes": 100, "mem_limit_bytes": 1000, "mem_pct": 10.0}
    ])
    store.record(base, sys_sample, [
        {"container": "deployer-demo-j1", "app_name": "demo", "cpu_pct": 10.0,
         "mem_used_bytes": 1000, "mem_limit_bytes": 10000, "mem_pct": 10.0,
         "net_rx_bytes": 1000, "net_tx_bytes": 500, "block_read_bytes": 2000, "block_write_bytes": 1000, "pids": 5},
        {"container": "nginx", "app_name": "", "cpu_pct": 1.0,
         "mem_used_bytes": 500, "mem_limit_bytes": 10000, "mem_pct": 5.0},
    ])
    store.record(base + 10, sys_sample, [
        {"container": "deployer-demo-j1", "app_name": "demo", "cpu_pct": 20.0,
         "mem_used_bytes": 2000, "mem_limit_bytes": 10000, "mem_pct": 20.0,
         "net_rx_bytes": 3000, "net_tx_bytes": 1500, "block_read_bytes": 4000, "block_write_bytes": 2000, "pids": 6},
    ])
    # Redeploy switches container to j2 with counters reset to smaller numbers; rate must clamp cleanly to 0.
    store.record(base + 20, sys_sample, [
        {"container": "deployer-demo-j2", "app_name": "demo", "cpu_pct": 15.0,
         "mem_used_bytes": 1500, "mem_limit_bytes": 10000, "mem_pct": 15.0,
         "net_rx_bytes": 200, "net_tx_bytes": 100, "block_read_bytes": 0, "block_write_bytes": 0, "pids": 4},
    ])

    sys_hist = store.system_history(base - 100000)
    assert len(sys_hist) == 3  # The >24h sample at base-90000 was pruned.
    assert sys_hist[0]["mem_pct"] == 25.0
    assert sys_hist[0]["disk_pct"] == 10.0

    app_hist = store.container_history(base - 10, app_name="demo")
    assert [p["container"] for p in app_hist] == ["deployer-demo-j1", "deployer-demo-j1", "deployer-demo-j2"]
    assert app_hist[1]["net_rx_rate"] == 200.0
    assert app_hist[1]["net_tx_rate"] == 100.0
    assert app_hist[2]["net_rx_rate"] == 0.0

    latest = store.latest_containers()
    assert {row["container"] for row in latest} == {"deployer-demo-j1", "deployer-demo-j2", "nginx"}

    store.delete_app("demo")
    assert store.container_history(base - 10, app_name="demo") == []


def test_monitoring_collector_and_web_endpoints(tmp_path):
    from deployer import create_app
    from deployer.config import Settings
    from test_deployment import FakeDocker, FakeRouter, FakeGit

    class StatsDocker(FakeDocker):
        def stats(self, container):
            return {
                "container": container, "cpu": "8.00%", "mem": "64MiB / 1GiB", "mem_perc": "6.25%",
                "net_io": "10KB / 5KB", "block_io": "1MB / 0B",
                "cpu_pct": 8.0, "mem_used_bytes": 64 * 1024**2, "mem_limit_bytes": 1024**3, "mem_pct": 6.25,
                "net_rx_bytes": 10000, "net_tx_bytes": 5000,
                "block_read_bytes": 1_000_000, "block_write_bytes": 0, "pids": 3,
            }

        def all_stats(self):
            return [
                self.stats("deployer-demo-j1"),
                {
                    "container": "nginx", "cpu": "0.50%", "mem": "16MiB / 1GiB", "mem_perc": "1.56%",
                    "net_io": "2MB / 1MB", "block_io": "0B / 0B",
                    "cpu_pct": 0.5, "mem_used_bytes": 16 * 1024**2, "mem_limit_bytes": 1024**3, "mem_pct": 1.56,
                    "net_rx_bytes": 2_000_000, "net_tx_bytes": 1_000_000,
                    "block_read_bytes": 0, "block_write_bytes": 0, "pids": 2,
                },
            ]

    settings = Settings(tmp_path, "apps.example.com", "test@example.com", "password", "session-secret",
                        panel_domain="deploy.example.com", conf_dir=tmp_path / "conf")
    application = create_app(settings, dependencies={"docker": StatsDocker(), "router": FakeRouter(),
                                                     "repository": FakeGit(tmp_path)})
    application.config["TESTING"] = True
    svc = application.extensions["deployer"]
    svc["apps"].create(config())
    svc["apps"].activate("demo", {**config(), "container": "deployer-demo-j1", "sha": "abc123"})

    now = time.time()
    svc["collector"].collect_once(ts=now - 60)
    svc["collector"].collect_once(ts=now)

    client = application.test_client()
    assert client.get("/monitoring", base_url="https://deploy.example.com").status_code == 302
    assert client.get("/monitoring/data.json", base_url="https://deploy.example.com").status_code == 302

    with client.session_transaction(base_url="https://deploy.example.com") as session:
        session["auth"] = True

    page = client.get("/monitoring", base_url="https://deploy.example.com")
    assert page.status_code == 200
    assert "System Monitoring" in page.text
    assert 'href="/monitoring"' in page.text

    payload = client.get("/monitoring/data.json?range=24h", base_url="https://deploy.example.com").get_json()
    assert payload["range"] == "24h"
    assert len(payload["system"]) == 2
    assert [c["container"] for c in payload["containers"]] == ["deployer-demo-j1", "nginx"]
    assert payload["containers"][0]["app_name"] == "demo"
    assert payload["containers"][1]["app_name"] == ""
    assert payload["selected"]["app_name"] == "demo"
    assert len(payload["selected"]["history"]) == 2

    sys_payload = client.get("/monitoring/data.json?range=1h&container=nginx", base_url="https://deploy.example.com").get_json()
    assert sys_payload["selected"]["container"] == "nginx"
    assert len(sys_payload["selected"]["history"]) == 2

    app_stats = client.get("/apps/demo/stats.json?range=24h", base_url="https://deploy.example.com").get_json()
    assert app_stats["stats"]["cpu"] == "8.00%"
    assert app_stats["stats"]["pids"] == 3
    assert app_stats["range"] == "24h"
    assert len(app_stats["history"]) == 2

    live_mon = client.get("/monitoring/data.json?range=24h&charts=0", base_url="https://deploy.example.com").get_json()
    assert "system" not in live_mon
    assert "history" not in live_mon["selected"]
    assert len(live_mon["containers"]) == 2

    live_app = client.get("/apps/demo/stats.json?range=24h&charts=0", base_url="https://deploy.example.com").get_json()
    assert live_app["stats"]["cpu"] == "8.00%"
    assert "history" not in live_app
