"""GitHub Actions가 SSH 표준 입력으로 보내 VM에서 실행하는 배포 스크립트.

앱 비밀 값은 VM의 .env에 유지한다. Docker/HTTP 출력은 필요한 값만 읽고,
배포 실패 로그는 .env 값을 가린 뒤 .deploy/에 저장한다.
"""

import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class DeploymentError(RuntimeError):
    pass


def request_json(url: str, timeout: float = 5) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        if response.status != 200:
            raise DeploymentError("상태 확인 HTTP 응답 오류")
        value = json.load(response)
    if not isinstance(value, dict):
        raise DeploymentError("상태 확인 JSON 형식 오류")
    return value


def redact(text: str, env_text: str) -> str:
    values: list[str] = []
    for line in env_text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        value = line.split("=", 1)[1].strip()
        try:
            parsed = shlex.split(value, comments=True)
        except ValueError:
            parsed = []
        values.extend(part for part in [value.strip("\"'"), *parsed] if part)
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    return text


class Deployment:
    def __init__(self, root: Path, sha: str, public_url: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise DeploymentError("전체 커밋 SHA가 필요합니다")
        self.root = root
        self.sha = sha
        self.public_url = public_url.rstrip("/")
        self.state = root / ".deploy"
        self.images_file = self.state / "images.json"
        self.timeout = 120
        self.deadline: float | None = None

    def remaining(self, maximum: float) -> float:
        if self.deadline is None:
            return maximum
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise DeploymentError("상태 확인 제한 시간 초과")
        return min(maximum, remaining)

    def run(self, *args: str) -> str:
        # 이전 Compose 파일의 필수 build 인자도 조회 시 해석할 수 있게 한다.
        # --no-build로 실행하므로 이 값이 이미지의 /version을 바꾸지는 않는다.
        env = {**os.environ, "GIT_SHA": self.sha, "DEPLOYED_AT": "image-metadata"}
        try:
            result = subprocess.run(
                args, cwd=self.root, env=env, text=True, capture_output=True, check=True, timeout=self.remaining(300)
            )
        except (subprocess.SubprocessError, OSError) as error:
            # 명령 인자나 원본 출력을 노출하지 않는다.
            raise DeploymentError(f"{args[0]} 명령 실패") from error
        return result.stdout.strip()

    def compose(self, *args: str) -> str:
        command = [
            "docker",
            "compose",
            "--project-name",
            "idol-chatbot",
            "--project-directory",
            str(self.root),
            "--env-file",
            str(self.root / ".env"),
            "-f",
            str(self.root / "compose.yaml"),
        ]
        if self.images_file.exists():
            command.extend(["-f", str(self.images_file)])
        return self.run(*command, *args)

    def write_json(self, path: Path, value: object) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)

    def running_images(self) -> dict[str, str]:
        images = {}
        for service in ("app", "nginx"):
            container = self.compose("ps", "--all", "--quiet", service)
            if not container or "\n" in container:
                raise DeploymentError(f"{service} 컨테이너가 하나 있어야 합니다")
            state = self.run("docker", "inspect", "--format", "{{.State.Status}}", container)
            if state != "running":
                raise DeploymentError(f"{service} 컨테이너가 실행 중이 아닙니다")
            images[service] = self.run("docker", "inspect", "--format", "{{.Image}}", container)
            if service == "app":
                mounts = json.loads(self.run("docker", "inspect", "--format", "{{json .Mounts}}", container))
                if not any(
                    mount.get("Name") == "idol-chatbot_idol-data"
                    and mount.get("Destination") == "/var/lib/idol-chatbot"
                    for mount in mounts
                ):
                    raise DeploymentError("기존 데이터 볼륨 연결을 확인할 수 없습니다")
        return images

    def image_override(self, images: dict[str, str]) -> dict[str, Any]:
        return {"services": {name: {"image": image} for name, image in images.items()}}

    def wait_ready(self, expected_sha: str, expected_time: str | None = None) -> dict[str, Any]:
        self.deadline = time.monotonic() + self.timeout
        try:
            while time.monotonic() < self.deadline:
                try:
                    self.running_images()
                    health = request_json(self.public_url + "/health", timeout=self.remaining(5))
                    version = request_json(self.public_url + "/version", timeout=self.remaining(5))
                    if (
                        health == {"status": "ok"}
                        and version.get("git_sha") == expected_sha
                        and isinstance(version.get("deployed_at"), str)
                        and version.get("deployed_at") not in ("", "unknown")
                        and (expected_time is None or version.get("deployed_at") == expected_time)
                    ):
                        return version
                except (DeploymentError, OSError, ValueError, urllib.error.URLError):
                    pass
                time.sleep(min(3, max(0, self.deadline - time.monotonic())))
        finally:
            self.deadline = None
        raise DeploymentError("120초 안에 컨테이너·상태·버전 확인 실패")

    def failure_logs(self, error: Exception) -> None:
        details: list[str] = []
        cause: BaseException | None = error
        while cause is not None:
            if isinstance(cause, subprocess.CalledProcessError):
                details.extend(value for value in (cause.stdout, cause.stderr) if isinstance(value, str))
            cause = cause.__cause__
        try:
            logs = self.compose("logs", "--no-color", "--tail", "80", "app", "nginx")
            details.append(logs)
        except DeploymentError:
            details.append("컨테이너 로그 수집 실패")
        try:
            safe_logs = redact("\n".join(details), (self.root / ".env").read_text(encoding="utf-8"))
            (self.state / "failure.log").write_text(safe_logs, encoding="utf-8")
            print("오류 로그 저장: ~/idol-chatbot/.deploy/failure.log", file=sys.stderr)
        except OSError:
            print("오류 로그 수집 실패", file=sys.stderr)

    def execute(self) -> None:
        if not (self.root / ".env").is_file():
            raise DeploymentError("VM .env 파일이 필요합니다")
        if self.run("git", "status", "--porcelain", "--untracked-files=no"):
            raise DeploymentError("VM의 커밋하지 않은 변경을 먼저 확인해야 합니다")
        self.state.mkdir(mode=0o700, exist_ok=True)
        self.state.chmod(0o700)
        previous_commit = self.run("git", "rev-parse", "HEAD")
        previous_images = self.running_images()
        previous_version = request_json("http://127.0.0.1:8001/version")
        previous_sha = previous_version.get("git_sha", "")
        previous_time = previous_version.get("deployed_at", "")
        if not re.fullmatch(r"[0-9a-f]{40}", previous_sha) or not previous_time:
            raise DeploymentError("직전 버전 정보를 확인할 수 없습니다")
        self.wait_ready(previous_sha, previous_time)
        previous_files = {name: (self.root / name).read_bytes() for name in ("compose.yaml", "nginx.conf")}
        backup = self.state / "previous"
        backup.mkdir(exist_ok=True)
        for name, content in previous_files.items():
            (backup / name).write_bytes(content)
        self.write_json(backup / "images.json", self.image_override(previous_images))
        self.write_json(backup / "version.json", {**previous_version, "config_commit": previous_commit})

        code_changed = False
        containers_changed = False
        stage = "대상 커밋 받기"
        try:
            self.run("git", "fetch", "origin", self.sha)
            code_changed = True
            self.run("git", "switch", "--detach", self.sha)
            self.write_json(
                self.images_file, self.image_override({"app": f"ghcr.io/asong9710/idol-chatbot:{self.sha}"})
            )
            stage = "Compose 설정 검사"
            self.compose("config", "--quiet")
            model = json.loads(self.compose("config", "--format", "json"))
            if (
                set(model["services"]) != {"app", "nginx"}
                or model["volumes"]["idol-data"]["name"] != "idol-chatbot_idol-data"
            ):
                raise DeploymentError("앱·nginx 두 서비스와 기존 데이터 볼륨을 유지해야 합니다")
            mounts = model["services"]["app"].get("volumes", [])
            if not any(
                mount.get("source") == "idol-data" and mount.get("target") == "/var/lib/idol-chatbot"
                for mount in mounts
            ):
                raise DeploymentError("앱의 기존 데이터 볼륨 연결을 유지해야 합니다")
            stage = "이미지 다운로드"
            self.compose("pull", "app", "nginx")
            # nginx도 다운로드한 정확한 이미지를 기록해 복구 시 latest에 의존하지 않는다.
            nginx_image = self.run(
                "docker", "image", "inspect", "--format", "{{.Id}}", model["services"]["nginx"]["image"]
            )
            self.write_json(
                self.images_file,
                self.image_override(
                    {
                        "app": f"ghcr.io/asong9710/idol-chatbot:{self.sha}",
                        "nginx": nginx_image,
                    }
                ),
            )
            stage = "nginx 설정 검사"
            self.compose("run", "--rm", "--no-deps", "-T", "--pull", "never", "nginx", "nginx", "-t")
            containers_changed = True
            stage = "컨테이너 교체"
            self.compose("up", "-d", "--no-build", "--pull", "never", "--force-recreate", "app", "nginx")
            stage = "상태와 버전 확인"
            version = self.wait_ready(self.sha)
            self.write_json(
                self.state / "last-success.json",
                {
                    **version,
                    "config_commit": self.sha,
                    "images": self.running_images(),
                },
            )
        except Exception as error:
            print(f"실패 단계: {stage}", file=sys.stderr)
            self.failure_logs(error)
            try:
                if code_changed:
                    self.run("git", "switch", "--detach", previous_commit)
                    for name, content in previous_files.items():
                        (self.root / name).write_bytes(content)
                    self.write_json(self.images_file, self.image_override(previous_images))
                if containers_changed:
                    self.compose("up", "-d", "--no-build", "--pull", "never", "--force-recreate", "app", "nginx")
                    self.wait_ready(previous_sha, previous_time)
            except Exception as rollback_error:
                raise DeploymentError(
                    "배포 실패. 이전 버전 복구도 실패했습니다. VM 확인이 필요합니다"
                ) from rollback_error
            raise DeploymentError("배포 실패. 기존 서비스 유지 또는 이전 버전 복구 완료") from error
        print(f"배포 성공: {self.sha}")


def main() -> int:
    os.umask(0o077)
    if len(sys.argv) != 3:
        print("사용법: deploy.py COMMIT_SHA PUBLIC_URL", file=sys.stderr)
        return 1
    try:
        Deployment(Path.home() / "idol-chatbot", sys.argv[1], sys.argv[2]).execute()
    except Exception as error:
        # 외부 명령/HTTP 오류 내용에 비밀 값이 포함될 수 있어 원문은 출력하지 않는다.
        message = str(error) if isinstance(error, DeploymentError) else "배포 사전 확인 실패"
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
