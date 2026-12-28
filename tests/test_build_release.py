"""Release files: version rule, archive contents, notices and manifest."""

import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

from scripts.release import build_release

IMAGE = "ghcr.io/example/controller@sha256:" + "a" * 64


@pytest.mark.parametrize(("tag", "version"), [("v1.0.0", "1.0.0"), ("v1.0.0-rc.2", "1.0.0-rc.2")])
def test_tag_names_the_project_version(tag: str, version: str) -> None:
    assert build_release.release_version(tag, "1.0.0") == version


@pytest.mark.parametrize("tag", ["v1.0.1", "1.0.0", "v1.0.0-beta", "v1x0.0", "v1.0.0-rc.1;ls"])
def test_other_tags_are_refused(tag: str) -> None:
    with pytest.raises(SystemExit):
        build_release.release_version(tag, "1.0.0")


def test_web_notices_fall_back_to_the_declared_licence(tmp_path: Path) -> None:
    (tmp_path / "with").mkdir()
    (tmp_path / "with" / "LICENSE.md").write_text("Full text")
    (tmp_path / "without").mkdir()
    licenses: dict[str, list[dict[str, object]]] = {
        "MIT": [
            {"name": name, "versions": ["1"], "paths": [str(tmp_path / name)]}
            for name in ("with", "without")
        ]
    }
    notices = build_release.web_notices(licenses)
    assert notices["with 1"] == ["Full text"]
    assert "MIT" in notices["without 1"][0]


def test_a_package_without_licence_text_stops_the_release() -> None:
    with pytest.raises(SystemExit, match="unknown 1"):
        build_release.render_notices({"unknown 1": []})


def test_release_files_agree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    licenses = tmp_path / "licenses.json"
    licenses.write_text("{}")
    out = tmp_path / "dist"
    argv = ["build", "--tag", "v1.0.0-rc.1", "--image", IMAGE]
    argv += ["--web-licenses", str(licenses), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    build_release.main()

    manifest = json.loads((out / "manifest.json").read_text())
    archive = (out / manifest["archive"]).read_bytes()
    assert manifest["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    assert manifest["image"] == IMAGE
    assert manifest["schema_version"] == build_release.schema_version() > 1
    for line in (out / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ")
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest

    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        names = {name.removeprefix("ai-team-1.0.0-rc.1/") for name in tar.getnames()}
        identity = tar.extractfile("ai-team-1.0.0-rc.1/release.json")
        assert identity is not None
        assert json.load(identity) == {"version": "1.0.0-rc.1", "git_sha": manifest["git_sha"]}
    assert "scripts/install_worker_service.sh" in names
    assert {"worker_main.py", "uv.lock", "compose.yaml", "src/worker/agent.py"} <= names
    assert not [n for n in names if n.startswith((".ai", ".env", "tests", "state", "logs"))]
    assert "fastapi" in (out / "THIRD_PARTY_NOTICES.txt").read_text().lower()


def test_an_unpinned_image_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv = ["build", "--tag", "v1.0.0", "--image", "ghcr.io/example/controller:latest"]
    argv += ["--web-licenses", str(tmp_path / "x"), "--out", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="digest"):
        build_release.main()
