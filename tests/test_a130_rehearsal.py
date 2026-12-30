"""A130 rehearsal: deliberately broken, must never be merged."""

import pytest

import src.orchestrator


def test_patches_wiring_that_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(src.orchestrator, "a130_missing_name", object(), raising=False)
    assert src.orchestrator.a130_missing_name is not None
