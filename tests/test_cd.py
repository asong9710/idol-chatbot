import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import deploy

OLD_SHA = "1" * 40
NEW_SHA = "2" * 40
OLD_VERSION = {"git_sha": OLD_SHA, "deployed_at": "2026-12-31T08:00:00Z"}
NEW_VERSION = {"git_sha": NEW_SHA, "deployed_at": "2027-01-01T08:00:00Z"}
PROJECT = Path(__file__).resolve().parents[1]


class FakeVM:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.current_sha = OLD_SHA
        self.running_sha = OLD_SHA
        self.calls: list[tuple[str, ...]] = []
        self.fail: str | None = None
        self.bad_version = False
        self.bad_health = False
        self.startup_failures = 0
        self.rollback_fails = False
        self.missing_volume = False
        self.changed_volume = False
        self.nginx_ref = "nginx:alpine"
        self.clock = 0.0
        self.secret = "example-value-not-to-log"
        self.env_content = f"SERVICE_API_KEY={self.secret}\nUV_CACHE_DIR=/tmp/uv-cache\n"
        (root / ".env").write_text(self.env_content)
        (root / "compose.yaml").write_text("previous compose\n")
        (root / "nginx.conf").write_text("previous nginx\n")
        self.deployment = deploy.Deployment(root, NEW_SHA, "http://example.invalid:8001")

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    def run(self, *args: str) -> str:
        self.calls.append(args)
        if args[:3] == ("git", "status", "--porcelain"):
            return ""
        if args[:3] == ("git", "rev-parse", "HEAD"):
            return OLD_SHA
        if args[:2] == ("git", "fetch"):
            if self.fail == "fetch":
                raise deploy.DeploymentError("fetch failed")
            return ""
        if args[:2] == ("git", "switch"):
            self.current_sha = args[-1]
            for name in ("compose.yaml", "nginx.conf"):
                (self.root / name).write_text(f"config for {self.current_sha}")
            return ""
        if args[:2] == ("docker", "inspect"):
            template, container = args[-2:]
            if template == "{{.State.Status}}":
                return "running"
            if template == "{{.Image}}":
                return f"sha256:{container}-{self.running_sha}"
            if template == "{{json .Mounts}}":
                return json.dumps(
                    []
                    if self.missing_volume
                    else [
                        {
                            "Name": "idol-chatbot_idol-data",
                            "Destination": "/var/lib/idol-chatbot",
                        }
                    ]
                )
        if args[:3] == ("docker", "image", "inspect"):
            return "sha256:new-nginx"
        if args[:2] == ("docker", "compose"):
            # 실제 Deployment.compose가 전달한 옵션과 명령을 함께 검증한다.
            assert args[args.index("--project-name") + 1] == "idol-chatbot"
            assert args[args.index("--env-file") + 1] == str(self.root / ".env")
            command_index = next(
                i
                for i, value in enumerate(args)
                if value
                in {
                    "ps",
                    "config",
                    "pull",
                    "run",
                    "up",
                    "logs",
                }
            )
            command = args[command_index:]
            if command[0] == "ps":
                return command[-1]
            if command[0] == "logs":
                return f"app failed with {self.secret}"
            if self.fail == command[0] and self.current_sha == NEW_SHA:
                if command[0] == "up":
                    self.running_sha = NEW_SHA  # 부분 교체 후 실패도 복구해야 한다.
                raise deploy.DeploymentError("simulated command failure")
            if command == ("config", "--format", "json"):
                return json.dumps(
                    {
                        "services": {
                            "app": {"volumes": [{"source": "idol-data", "target": "/var/lib/idol-chatbot"}]},
                            "nginx": {"image": self.nginx_ref},
                        },
                        "volumes": {
                            "idol-data": {
                                "name": "different-volume" if self.changed_volume else "idol-chatbot_idol-data"
                            }
                        },
                    }
                )
            if command[0] == "up":
                assert "--no-build" in command
                assert "--force-recreate" in command
                assert command[command.index("--pull") + 1] == "never"
                if self.current_sha == OLD_SHA and self.rollback_fails:
                    raise deploy.DeploymentError("rollback failed")
                self.running_sha = self.current_sha
            return ""
        raise AssertionError(f"unexpected command: {args}")

    def request(self, url: str, timeout: float = 5) -> dict[str, Any]:
        if url.endswith("/health"):
            if self.running_sha == NEW_SHA and self.startup_failures:
                self.startup_failures -= 1
                raise OSError("starting")
            if self.bad_health and self.running_sha == NEW_SHA:
                raise OSError("connection refused")
            return {"status": "ok"}
        if self.running_sha == NEW_SHA:
            return OLD_VERSION.copy() if self.bad_version else NEW_VERSION.copy()
        return OLD_VERSION.copy()


@pytest.fixture
def vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeVM:
    vm = FakeVM(tmp_path)
    monkeypatch.setattr(vm.deployment, "run", vm.run)
    monkeypatch.setattr(deploy, "request_json", vm.request)
    monkeypatch.setattr(deploy.time, "monotonic", lambda: vm.clock)
    monkeypatch.setattr(deploy.time, "sleep", vm.sleep)
    return vm


def test_success_deploys_exact_commit_preserves_env_and_saves_previous_images(vm: FakeVM) -> None:
    vm.deployment.execute()

    state = vm.root / ".deploy"
    assert vm.current_sha == vm.running_sha == NEW_SHA
    assert (vm.root / ".env").read_text() == vm.env_content
    assert (state / "previous" / "compose.yaml").read_text() == "previous compose\n"
    previous_images = json.loads((state / "previous" / "images.json").read_text())
    assert previous_images["services"]["app"]["image"] == f"sha256:app-{OLD_SHA}"
    assert previous_images["services"]["nginx"]["image"] == f"sha256:nginx-{OLD_SHA}"
    current_images = json.loads((state / "images.json").read_text())
    assert current_images["services"]["app"]["image"] == f"ghcr.io/asong9710/idol-chatbot:{NEW_SHA}"
    assert json.loads((state / "last-success.json").read_text())["git_sha"] == NEW_SHA
    assert ("git", "fetch", "origin", NEW_SHA) in vm.calls
    assert ("git", "switch", "--detach", NEW_SHA) in vm.calls
    commands = [
        next((value for value in call[2:] if value in {"config", "pull", "run", "up"}), "")
        for call in vm.calls
        if call[:2] == ("docker", "compose")
    ]
    assert commands.index("config") < commands.index("pull") < commands.index("run") < commands.index("up")


def test_application_startup_is_retried_before_deployment_is_accepted(vm: FakeVM) -> None:
    vm.startup_failures = 2
    vm.deployment.execute()
    assert vm.running_sha == NEW_SHA
    assert vm.clock == 6
    assert (vm.root / ".deploy" / "last-success.json").exists()


@pytest.mark.parametrize("failure", ["fetch", "config", "pull", "run"])
def test_preflight_failure_keeps_running_containers_and_restores_configuration(vm: FakeVM, failure: str) -> None:
    vm.fail = failure
    with pytest.raises(deploy.DeploymentError, match="기존 서비스 유지"):
        vm.deployment.execute()

    assert vm.current_sha == vm.running_sha == OLD_SHA
    assert (vm.root / "compose.yaml").read_text() == "previous compose\n"
    assert (vm.root / "nginx.conf").read_text() == "previous nginx\n"
    assert (vm.root / ".env").read_text() == vm.env_content
    assert not any("up" in call for call in vm.calls)
    assert not (vm.root / ".deploy" / "last-success.json").exists()


@pytest.mark.parametrize("failure", ["up", "health", "version"])
def test_failed_replacement_rolls_back_both_images_and_configs_but_reports_failure(vm: FakeVM, failure: str) -> None:
    vm.fail = failure
    vm.bad_health = failure == "health"
    vm.bad_version = failure == "version"
    state = vm.root / ".deploy"
    state.mkdir()
    last_success = state / "last-success.json"
    last_success.write_text(json.dumps(OLD_VERSION))

    with pytest.raises(deploy.DeploymentError, match="복구 완료"):
        vm.deployment.execute()

    assert vm.current_sha == vm.running_sha == OLD_SHA
    assert json.loads(last_success.read_text()) == OLD_VERSION
    assert (vm.root / "compose.yaml").read_text() == "previous compose\n"
    assert (vm.root / "nginx.conf").read_text() == "previous nginx\n"
    images = json.loads((state / "images.json").read_text())["services"]
    assert images["app"]["image"] == f"sha256:app-{OLD_SHA}"
    assert images["nginx"]["image"] == f"sha256:nginx-{OLD_SHA}"
    assert (vm.root / ".env").read_text() == vm.env_content
    assert vm.secret not in (state / "failure.log").read_text()
    assert "[REDACTED]" in (state / "failure.log").read_text()
    if failure in {"health", "version"}:
        assert vm.clock == 120


def test_rollback_failure_is_reported_without_success_record(vm: FakeVM) -> None:
    vm.bad_version = True
    vm.rollback_fails = True
    with pytest.raises(deploy.DeploymentError, match="복구도 실패"):
        vm.deployment.execute()
    assert not (vm.root / ".deploy" / "last-success.json").exists()


def test_missing_existing_data_volume_prevents_deployment(vm: FakeVM) -> None:
    vm.missing_volume = True
    with pytest.raises(deploy.DeploymentError, match="데이터 볼륨"):
        vm.deployment.execute()
    assert not any(call[:2] == ("git", "fetch") for call in vm.calls)


def test_new_config_cannot_replace_existing_data_volume(vm: FakeVM) -> None:
    vm.changed_volume = True
    with pytest.raises(deploy.DeploymentError):
        vm.deployment.execute()
    assert vm.current_sha == vm.running_sha == OLD_SHA
    assert not any("pull" in call or "up" in call for call in vm.calls)


def test_nginx_image_change_in_compose_is_honored(vm: FakeVM) -> None:
    vm.nginx_ref = "nginx:stable-alpine"
    vm.deployment.execute()
    assert ("docker", "image", "inspect", "--format", "{{.Id}}", vm.nginx_ref) in vm.calls


def test_redaction_handles_quoted_values_and_inline_comments() -> None:
    text = "first-private-value second private value"
    env = 'FIRST=first-private-value # comment\nSECOND="second private value"\n'
    assert deploy.redact(text, env) == "[REDACTED] [REDACTED]"


def test_command_failure_does_not_expose_captured_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, args, output="private output", stderr="private error")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(deploy.DeploymentError) as error:
        deploy.Deployment(tmp_path, NEW_SHA, "http://example.invalid").run("docker", "compose", "config")
    assert str(error.value) == "docker 명령 실패"


def test_workflow_limits_prs_to_checks_and_serializes_main_deployments() -> None:
    workflow = yaml.load((PROJECT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    assert workflow["on"]["pull_request"]["branches"] == ["main"]
    assert workflow["on"]["push"]["branches"] == ["main"]
    assert workflow["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    jobs = workflow["jobs"]
    assert jobs["checks"]["name"] == "quality-checks"
    assert jobs["build-and-push"]["needs"] == "checks"
    assert jobs["deploy"]["needs"] == "build-and-push"
    for name in ("build-and-push", "deploy"):
        assert jobs[name]["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert workflow["permissions"] == {"contents": "read"}
    assert jobs["build-and-push"]["permissions"] == {"contents": "read", "packages": "write"}
    assert jobs["deploy"]["permissions"] == {"contents": "read"}


def test_compose_keeps_existing_project_and_volume_and_allows_image_selection() -> None:
    compose = yaml.safe_load((PROJECT / "compose.yaml").read_text())
    assert compose["name"] == "idol-chatbot"
    assert set(compose["services"]) == {"app", "nginx"}
    assert compose["services"]["app"]["image"] == "${APP_IMAGE:-ghcr.io/asong9710/idol-chatbot:latest}"
    assert compose["services"]["app"]["volumes"] == ["idol-data:/var/lib/idol-chatbot"]
    assert "ports" not in compose["services"]["app"]
    assert compose["services"]["nginx"]["ports"] == ["8001:80"]
