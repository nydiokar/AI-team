#!/usr/bin/env python3
"""
Artifact schema validation tests (Windows-first).

Uses the built-in sample artifact creator and validator to avoid external deps.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

# Ensure src import path
sys.path.insert(0, str(Path(__file__).parent.parent))

from config import config
from main import _create_sample_artifact, _validate_artifacts  # type: ignore


def test_sample_artifact_conforms_to_schema():
    # Arrange: create a fresh sample artifact
    _create_sample_artifact()

    # Act + Assert: run validator; it raises SystemExit(0) on success
    try:
        _validate_artifacts(["--ignore-legacy"])  # legacy skip to be lenient on old files
    except SystemExit as e:  # pytest-friendly
        assert e.code == 0

    # Sanity check: at least one json artifact exists
    results_dir = Path(config.system.results_dir)
    artifacts = list(results_dir.glob("*.json"))
    assert artifacts, "Expected at least one artifact in results/"


def test_sample_artifact_timestamp_is_utc_aware():
    """The sample writer must use the gateway's UTC-aware storage convention."""
    _create_sample_artifact()

    results_dir = Path(config.system.results_dir)
    samples = sorted(results_dir.glob("sample_*.json"))
    assert samples
    payload = json.loads(samples[-1].read_text(encoding="utf-8"))
    raw = payload["timestamp"]
    parsed = datetime.fromisoformat(raw)
    assert parsed.tzinfo is not None, f"sample timestamp must carry an offset: {raw}"
    assert raw.endswith("+00:00"), f"sample timestamp must be UTC: {raw}"
