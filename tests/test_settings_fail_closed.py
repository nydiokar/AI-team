"""Fail-closed validation for authority-bearing default-model settings."""

import logging
import sys

from config.settings import Config


def test_default_model_fails_closed_when_catalog_unavailable(monkeypatch, caplog):
    """A missing model catalog must not bypass strict-backend rejection.

    Before the fix, the import-error fallback returned the raw env value, so a
    strict `claude` backend could receive an unvalidated model name.
    """
    monkeypatch.setitem(sys.modules, "config.models", None)
    with caplog.at_level(logging.WARNING):
        assert Config._validated_default_model("claude", "bogus-model") is None
    # Diagnostics name the backend and exception type, never the raw value.
    assert all("bogus-model" not in r.getMessage() for r in caplog.records)


def test_default_model_uses_catalog_validation(monkeypatch):
    monkeypatch.setattr("config.models.validate", lambda backend, value: f"validated:{value}")
    assert Config._validated_default_model("claude", "candidate") == "validated:candidate"
