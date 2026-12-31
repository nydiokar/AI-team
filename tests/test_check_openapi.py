"""The committed API schema check, against the real application and a changed one."""

from typing import Any

import pytest

from scripts.api_docs import generate_api_docs
from scripts.quality import check_openapi


def _committed() -> tuple[bytes, int]:
    path = check_openapi.OPENAPI_PATH
    return path.read_bytes(), path.stat().st_mtime_ns


def test_clean_tree_passes_and_writes_nothing() -> None:
    before = _committed()
    assert check_openapi.main() == 0
    assert _committed() == before


def test_changed_route_fails_and_names_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    build = generate_api_docs.build_control_api

    def with_another_route(orchestrator: Any) -> Any:
        app = build(orchestrator)

        @app.get("/api/added-after-the-schema")
        def added() -> None:
            return None

        return app

    monkeypatch.setattr(generate_api_docs, "build_control_api", with_another_route)
    before = _committed()

    assert check_openapi.main() == 1
    assert check_openapi.COMMAND in capsys.readouterr().err
    assert _committed() == before
