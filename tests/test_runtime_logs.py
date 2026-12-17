import io

from test_storage import config


def make_app(tmp_path, docker):
    from deployer import create_app
    from deployer.config import Settings
    from test_deployment import FakeRouter, FakeGit

    settings = Settings(tmp_path, "apps.example.com", "test@example.com", "password", "session-secret",
                        panel_domain="deploy.example.com", conf_dir=tmp_path / "conf")
    application = create_app(settings, dependencies={"docker": docker, "router": FakeRouter(),
                                                     "repository": FakeGit(tmp_path)})
    application.config["TESTING"] = True
    services = application.extensions["deployer"]
    client = application.test_client()
    with client.session_transaction(base_url="https://deploy.example.com") as session:
        session["auth"] = True
    return services, client


def log_docker():
    from test_deployment import FakeDocker

    class LogDocker(FakeDocker):
        output = ""
        calls = []

        def container_logs(self, container, tail=200, since=None):
            self.calls.append((container, tail, since))
            return self.output

    return LogDocker()


def get(client, query=""):
    return client.get(f"/apps/demo/runtime-log.json{query}", base_url="https://deploy.example.com")


def test_runtime_log_without_active_container(tmp_path):
    docker = log_docker()
    services, client = make_app(tmp_path, docker)
    services["apps"].create(config(), deploy=False)
    data = get(client).get_json()
    assert data == {"container": None, "state": "missing", "lines": [], "error": "", "truncated": False}
    assert docker.calls == []


def test_runtime_log_parses_redacts_and_dedupes(tmp_path):
    docker = log_docker()
    services, client = make_app(tmp_path, docker)
    # env holds both a real secret and a short value that also appears in every timestamp.
    services["apps"].create({**config(), "env": "PASSWORD=synthetic-secret\nDEBUG=1"}, deploy=True)
    assert services["worker"].step()
    container = services["apps"].get("demo")["active"]["container"]

    docker.output = (
        "2026-12-17T10:00:01.000000001Z starting\n"
        "2026-12-17T10:00:02.5Z password is synthetic-secret\n"
        "2026-12-17T10:00:02.5Z same instant\r\n"
        "Error response from daemon: synthetic-secret leaked in error\n"
    )
    data = get(client, "?tail=50").get_json()
    assert data["container"] == container and data["state"] == "running"
    assert docker.calls[-1] == (container, 50, None)
    assert [line["ts"] for line in data["lines"]] == [
        "2026-12-17T10:00:01.000000001Z", "2026-12-17T10:00:02.5Z", "2026-12-17T10:00:02.5Z"]
    assert data["lines"][1]["text"] == "password is [redacted]"
    assert data["lines"][2]["text"] == "same instant"
    assert "synthetic-secret" not in data["error"] and "Error response" in data["error"]

    # Docker's --since is inclusive: the client says it already has two lines at that instant.
    docker.output = ("2026-12-17T10:00:02.5Z password is synthetic-secret\n"
                     "2026-12-17T10:00:02.5Z same instant\n"
                     "2026-12-17T10:00:03Z next\n")
    data = get(client, "?since=2026-12-17T10:00:02.5Z&skip=2").get_json()
    assert [line["text"] for line in data["lines"]] == ["next"]
    assert docker.calls[-1][2] == "2026-12-17T10:00:02.5Z"


def test_runtime_log_rejects_bad_parameters(tmp_path):
    docker = log_docker()
    services, client = make_app(tmp_path, docker)
    services["apps"].create(config(), deploy=True)
    assert services["worker"].step()
    assert get(client, "?since=--details").status_code == 400
    assert get(client, "?since=10m").status_code == 400
    assert get(client, "?tail=abc").status_code == 400
    assert get(client, "?tail=999999").status_code == 200
    assert docker.calls[-1][1] == 5000


def test_docker_container_logs_command(tmp_path):
    from deployer.config import Settings
    from deployer.integrations.docker import Docker

    commands = []

    class Runner:
        def run(self, cmd, *args, **kwargs):
            commands.append((cmd, kwargs))
            return ""

    docker = Docker(Settings(tmp_path, "apps.example.com", "a@b.com", "pw", "sec"), Runner())
    docker.container_logs("deployer-demo-j1", tail=200, since="2026-12-17T10:00:00Z")
    cmd, kwargs = commands[-1]
    assert cmd == ["docker", "logs", "--timestamps", "--tail=200", "--since=2026-12-17T10:00:00Z", "deployer-demo-j1"]
    assert kwargs["check"] is False
