"""Build the files of one release from the current commit.

    python scripts/release/build_release.py --tag v1.2.3 --image <ref@sha256:...> \
        --web-licenses licenses.json --out dist

Writes the worker archive, third-party notices, manifest and SHA256SUMS. Run it in an
environment that holds only the runtime packages, because the notices describe that
environment. ``licenses.json`` is the output of ``pnpm licenses list --prod --json``.
Nothing is uploaded.
"""

import argparse
import gzip
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from importlib.metadata import distributions
from pathlib import Path

from pydantic import BaseModel

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.core.build_info import BuildInfo  # noqa: E402

# What a worker needs to run and sync itself, and what the controller host needs for Compose.
_ARCHIVE_PATHS = (
    "LICENSE",
    "__init__.py",
    "compose.yaml",
    "config",
    "docs/README.md",
    "main.py",
    "pyproject.toml",
    "scripts",
    "src",
    "uv.lock",
    "worker_main.py",
)
_LICENSE_FILE = re.compile(r"licen[cs]e|notice|copying", re.IGNORECASE)


class Manifest(BaseModel):
    """What an installer needs to fetch, verify and compare one release."""

    version: str
    git_sha: str
    schema_version: int
    image: str
    archive: str
    archive_sha256: str


def release_version(tag: str, project_version: str) -> str:
    """The version a tag names. It must be the project's, or a candidate for it."""
    if not re.fullmatch(rf"v{re.escape(project_version)}(-rc\.\d+)?", tag):
        raise SystemExit(
            f"Tag {tag} does not match the version in pyproject.toml: {project_version}"
        )
    return tag.removeprefix("v")


def schema_version() -> int:
    from src.control.db import _get_migrations

    return max(int(migration[0]) for migration in _get_migrations())


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=_ROOT, capture_output=True, check=True).stdout


def _head_sha() -> str:
    return _git("rev-parse", "HEAD").decode().strip()


def build_archive(version: str) -> bytes:
    """Tracked files only, so local configuration and state can never be included."""
    prefix = f"ai-team-{version}/"
    # An unpacked release has no git history, so it carries its own identity.
    identity = BuildInfo(version=version, git_sha=_head_sha()).model_dump_json()
    options = [f"--prefix={prefix}", f"--add-virtual-file={prefix}release.json:{identity}"]
    tar = _git("archive", "--format=tar", *options, "HEAD", *_ARCHIVE_PATHS)
    return gzip.compress(tar, mtime=0)


def _license_texts(folder: Path) -> list[str]:
    files = sorted(
        path for path in folder.iterdir() if path.is_file() and _LICENSE_FILE.search(path.name)
    )
    return [path.read_text(encoding="utf-8", errors="replace").strip() for path in files]


def python_notices() -> dict[str, list[str]]:
    notices: dict[str, list[str]] = {}
    for package in distributions():
        name = package.metadata["Name"]
        if name == "ai-task-orchestrator":
            continue
        paths = [Path(str(f.locate())) for f in package.files or [] if _LICENSE_FILE.search(f.name)]
        notices[f"{name} {package.version}"] = [
            path.read_text(encoding="utf-8", errors="replace").strip()
            for path in sorted(paths)
            if path.is_file() and path.suffix not in {".py", ".pyc"}
        ]
    return notices


def web_notices(licenses: dict[str, list[dict[str, object]]]) -> dict[str, list[str]]:
    notices: dict[str, list[str]] = {}
    for license_name, packages in licenses.items():
        for package in packages:
            versions, paths = package["versions"], package["paths"]
            assert isinstance(versions, list) and isinstance(paths, list)
            for version, path in zip(versions, paths, strict=True):
                # Some packages declare a licence without shipping its text.
                notices[f"{package['name']} {version}"] = _license_texts(Path(path)) or [
                    f"Licence declared by the package: {license_name}"
                ]
    return notices


def render_notices(notices: dict[str, list[str]]) -> str:
    missing = sorted(name for name, texts in notices.items() if not any(texts))
    if missing:
        raise SystemExit(f"No licence text for: {', '.join(missing)}")
    parts = ["Third-party software included in or installed by AI-Team.\n"]
    for name in sorted(notices, key=str.lower):
        parts.append(f"{'=' * 78}\n{name}\n{'=' * 78}\n" + "\n\n".join(notices[name]) + "\n")
    return "\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the files of one release.")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--image", required=True, help="published image, pinned by digest")
    parser.add_argument("--web-licenses", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    if not re.search(r"@sha256:[0-9a-f]{64}$", args.image):
        raise SystemExit("--image must be pinned by digest")
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = release_version(args.tag, project["version"])
    web = json.loads(args.web_licenses.read_text(encoding="utf-8"))
    archive = build_archive(version)
    archive_name = f"ai-team-{version}.tar.gz"
    manifest = Manifest(
        version=version,
        git_sha=_head_sha(),
        schema_version=schema_version(),
        image=args.image,
        archive=archive_name,
        archive_sha256=hashlib.sha256(archive).hexdigest(),
    )
    files = {
        archive_name: archive,
        "THIRD_PARTY_NOTICES.txt": render_notices(
            {**python_notices(), **web_notices(web)}
        ).encode(),
        "manifest.json": (manifest.model_dump_json(indent=2) + "\n").encode(),
    }
    sums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    args.out.mkdir(parents=True, exist_ok=True)
    for name, data in {**files, "SHA256SUMS": sums.encode()}.items():
        (args.out / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes")


if __name__ == "__main__":
    main()
