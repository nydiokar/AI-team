"""`main.py health` exit status."""

import json
from pathlib import Path

import pytest

import main


@pytest.fixture
def local_install(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("tasks_dir", "results_dir", "summaries_dir", "logs_dir"):
        monkeypatch.setattr(main.config.system, name, str(tmp_path / name))
    monkeypatch.setattr(main.config.telegram, "bot_token", "")
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")


def test_health_passes_without_telegram(
    local_install: None, capsys: pytest.CaptureFixture[str]
) -> None:
    main._health(["--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["checks"]["telegram_configured"] is False

    main._health([])
    text = capsys.readouterr().out
    assert "Health: OK" in text
    assert "FAIL" not in text


def test_health_fails_without_an_agent_cli(
    local_install: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(SystemExit) as exit_info:
        main._health(["--json"])
    assert exit_info.value.code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
