"""Check a publishable controller image: no bundled Claude binary, and it starts.

Run on a Docker host: python3 tests/fixtures/release_image_smoke.py <image>
Uses the standard library only. The container has no network and no published port.
"""

import json
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from uuid import uuid4

_MAX_FILE_MB = 60
_HEALTH = (
    "from urllib.request import urlopen;"
    "print(urlopen('http://127.0.0.1:9003/health', timeout=3).read().decode())"
)
_ENVIRONMENT = {
    "MESH_ENABLED": "true",
    "MESH_EMBEDDED_SERVER": "false",
    "CONTROL_API_BIND_HOST": "0.0.0.0",
    "GATEWAY_LOCAL_EXECUTION_ENABLED": "false",
    "WORKER_TOKEN": "smoke-worker",
    "DASHBOARD_TOKEN": "smoke-dashboard",
}


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if check and done.returncode:
        raise SystemExit(f"docker {args[0]} failed:\n{done.stdout}{done.stderr}")
    return done.stdout.strip()


def check_layers(image: str) -> None:
    """No layer may hold the binary, including one hidden by a later layer."""
    layers, files = 0, 0
    unexpected: list[str] = []
    with tempfile.TemporaryDirectory(prefix="release-image-") as directory:
        archive = Path(directory) / "image.tar"
        docker("save", "-o", str(archive), image)
        with tarfile.open(archive) as saved:
            for blob in saved:
                content = saved.extractfile(blob) if blob.isfile() else None
                if content is None:
                    continue
                try:
                    layer = tarfile.open(fileobj=content)
                except tarfile.ReadError:  # image metadata, not a layer
                    continue
                layers += 1
                with layer:
                    for entry in layer:
                        files += 1
                        bundled = "claude_agent_sdk/_bundled/" in entry.name
                        if bundled or entry.size > _MAX_FILE_MB << 20:
                            unexpected.append(f"{entry.name} ({entry.size >> 20} MB)")
    if layers < 2 or files < 1000:
        raise SystemExit(f"Could not read the image: {layers} layers, {files} files")
    if unexpected:
        raise SystemExit("Unexpected files:\n" + "\n".join(unexpected))
    print(f"no bundled binary in {files} files across {layers} layers")


def check_start(image: str) -> None:
    name = f"release-smoke-{uuid4().hex[:8]}"
    environment = [part for key, value in _ENVIRONMENT.items() for part in ("-e", f"{key}={value}")]
    docker("run", "-d", "--name", name, "--network", "none", *environment, image)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            body = docker("exec", name, "python", "-c", _HEALTH, check=False)
            if body and json.loads(body)["status"] == "ok":
                print(f"gateway answered: {body[:300]}")
                return
            time.sleep(2)
        raise SystemExit("The gateway did not become healthy:\n" + docker("logs", name)[-3000:])
    finally:
        docker("rm", "-f", name)


if __name__ == "__main__":
    check_layers(sys.argv[1])
    check_start(sys.argv[1])
