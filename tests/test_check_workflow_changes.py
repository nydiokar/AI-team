"""The workflow gate, run through the shell step of workflow-gate.yml on temporary repositories."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT: Path = Path(__file__).resolve().parents[1]
GATE: Path = ROOT / ".github/workflows/workflow-gate.yml"
SCRIPT: str = "scripts/quality/check_workflow_changes.py"
CI: str = ".github/workflows/ci.yml"
BASE_CI: str = """\
on: [pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - name: Run tests
        run: pytest
  isolated-docker:
    runs-on: ubuntu-latest
    steps:
      - run: docker build .
"""
GIT_ENV: dict[str, str] = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=GIT_ENV, capture_output=True, text=True, check=True
    ).stdout.strip()


def put(repo: Path, files: dict[str, str | None]) -> None:
    for name, content in files.items():
        path = repo / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def commit(repo: Path) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "c", "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-qb", "main")
    put(
        repo,
        {
            CI: BASE_CI,
            SCRIPT: (ROOT / SCRIPT).read_text(),
            "src/app.py": "x = 1\n",
            "README.md": "hi\n",
        },
    )
    commit(repo)
    git(repo, "checkout", "-qb", "pr")
    return repo


def gate(origin: Path, head: str | None = None) -> subprocess.CompletedProcess[str]:
    """Commit the pull request, check out main as the workflow does, and run its run step."""
    sha = head or commit(origin)
    git(origin, "update-ref", "refs/pull/1/head", sha)
    work = origin.parent / "work"
    git(origin.parent, "clone", "-q", "--branch", "main", str(origin), str(work))
    shim = origin.parent / "bin"
    shim.mkdir()
    # `uv run ... --with pyyaml python <script>` becomes this interpreter.
    (shim / "uv").write_text(
        f'#!/bin/sh\nwhile [ "$1" != python ]; do shift; done\nshift\nexec {sys.executable} "$@"\n'
    )
    (shim / "uv").chmod(0o755)
    run = yaml.safe_load(GATE.read_text())["jobs"]["workflow-gate"]["steps"][-1]["run"]
    env = {
        **GIT_ENV,
        "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}",
        "PR_NUMBER": "1",
        "HEAD_SHA": sha,
        "GITHUB_STEP_SUMMARY": str(origin.parent / "summary.md"),
    }
    return subprocess.run(
        ["bash", "-e", "-c", run], cwd=work, env=env, capture_output=True, text=True, check=False
    )


def verdict(done: subprocess.CompletedProcess[str], code: int, *expected: str) -> None:
    assert done.returncode == code, done.stdout + done.stderr
    for text in expected:
        assert text in done.stdout


def test_code_only_change_passes(origin: Path) -> None:
    put(origin, {"src/app.py": "x = 2\n"})
    verdict(gate(origin), 0, "no workflow or action changes")


def test_action_version_bump_passes_and_is_shown(origin: Path) -> None:
    put(origin, {CI: BASE_CI.replace("checkout@v7", "checkout@v8")})
    done = gate(origin)
    verdict(done, 0, "job test: changed step actions/checkout")
    assert "changed step actions/checkout" in (origin.parent / "summary.md").read_text()


@pytest.mark.parametrize(
    "extra", [".github/dependabot.yml", "docs/x.md", SCRIPT, "tests/test_check_workflow_changes.py"]
)
def test_allowlisted_companions_pass(origin: Path, extra: str) -> None:
    put(origin, {CI: BASE_CI + "# c\n", extra: "# changed\n"})
    # The base copy of the script judges, whatever the head did to it.
    verdict(gate(origin), 0, "workflow gate: pass")


@pytest.mark.parametrize("path", [CI, ".github/actions/a/action.yml"])
def test_workflow_with_code_fails(origin: Path, path: str) -> None:
    put(origin, {path: BASE_CI + "# c\n", "src/app.py": "x = 2\n"})
    verdict(gate(origin), 1, "its own pull request, first", "src/app.py")


def test_deleted_code_counts(origin: Path) -> None:
    put(origin, {CI: BASE_CI + "# c\n", "src/app.py": None})
    verdict(gate(origin), 1, "src/app.py")


@pytest.mark.parametrize(("source", "target"), [("src/app.py", "docs/app.md"), (CI, "src/ci.yml")])
def test_rename_judges_both_paths(origin: Path, source: str, target: str) -> None:
    (origin / target).parent.mkdir(parents=True, exist_ok=True)
    git(origin, "mv", source, target)
    put(origin, {".github/workflows/other.yml": "jobs:\n  o: {}\n"})
    verdict(gate(origin), 1, "its own pull request", "src/")


def test_mode_change_counts(origin: Path) -> None:
    put(origin, {CI: BASE_CI + "# c\n"})
    (origin / "src/app.py").chmod(0o755)
    verdict(gate(origin), 1, "src/app.py")


def test_mode_change_of_a_workflow_is_a_workflow_change(origin: Path) -> None:
    (origin / CI).chmod(0o755)
    put(origin, {"src/app.py": "x = 2\n"})
    verdict(gate(origin), 1, "its own pull request")


def test_symlink_named_like_markdown_fails(origin: Path) -> None:
    put(origin, {CI: BASE_CI + "# c\n"})
    (origin / "link.md").symlink_to("src/app.py")
    verdict(gate(origin), 1, "link.md")


def test_symlinked_action_fails(origin: Path) -> None:
    (origin / ".github/actions").mkdir()
    (origin / ".github/actions/a").symlink_to("../../src")
    verdict(gate(origin), 1, "symlinks and submodules")


def test_symlinked_workflow_cannot_be_judged(origin: Path) -> None:
    (origin / ".github/workflows/x.yml").symlink_to("../../src/app.py")
    verdict(gate(origin), 2, "not a regular file")


def test_submodule_fails(origin: Path) -> None:
    put(origin, {CI: BASE_CI + "# c\n"})
    git(origin, "add", "-A")
    git(origin, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor.md")
    git(origin, "commit", "-qm", "c")
    verdict(gate(origin, git(origin, "rev-parse", "HEAD")), 1, "vendor.md")


def test_main_moving_on_is_not_the_pull_requests_change(origin: Path) -> None:
    put(origin, {"src/app.py": "x = 2\n"})
    sha = commit(origin)
    git(origin, "checkout", "-q", "main")
    put(origin, {CI: BASE_CI + "# main\n"})
    commit(origin)
    verdict(gate(origin, sha), 0, "no workflow or action changes")


def test_no_merge_base_fails_closed(origin: Path) -> None:
    git(origin, "checkout", "-q", "--orphan", "lone")
    put(origin, {"src/app.py": "x = 2\n"})  # else the root commit is the base commit again
    verdict(gate(origin), 2, "no merge base")


def test_head_that_was_not_fetched_fails_closed(origin: Path) -> None:
    git(origin, "update-ref", "refs/pull/1/head", "main")
    done = subprocess.run(
        [sys.executable, str(ROOT / SCRIPT), "--repo", str(origin), "--base", "main"]
        + ["--head", "1" * 40],
        capture_output=True,
        text=True,
        check=False,
    )
    verdict(done, 2, "cannot judge")


def job(job_id: str, extra: str = "") -> str:
    return f"on: [pull_request]\njobs:\n  {job_id}:\n    runs-on: x\n{extra}    steps: []\n"


@pytest.mark.parametrize(
    "workflow",
    [
        job("test"),
        job("isolated-docker"),
        job("workflow-gate"),
        job("other", "    name: Test\n"),
        job("test", "    strategy:\n      matrix:\n        v: [1]\n"),
        job("test", "    uses: owner/repo/.github/workflows/w.yml@v1\n"),
    ],
)
def test_borrowed_required_name_fails(origin: Path, workflow: str) -> None:
    put(origin, {".github/workflows/other.yaml": workflow})
    verdict(gate(origin), 1, "uses the required check name")


def test_second_job_of_that_name_in_the_owner_fails(origin: Path) -> None:
    put(origin, {CI: BASE_CI + "  extra:\n    name: test\n    runs-on: x\n"})
    verdict(gate(origin), 1, "2 jobs are named test")


def test_computed_name_fails(origin: Path) -> None:
    extra = "    name: ${{ matrix.n }}\n    strategy:\n      matrix:\n        n: [test]\n"
    put(origin, {".github/workflows/other.yml": job("other", extra)})
    verdict(gate(origin), 1, "computed by an expression")


def test_local_action_outside_the_actions_directory_fails(origin: Path) -> None:
    put(origin, {".github/workflows/other.yml": job("other", "    uses: ./tools/w.yml\n")})
    verdict(gate(origin), 1, "uses local code outside")


@pytest.mark.parametrize(
    "text",
    ["jobs: [", "on: push\n", "jobs:\n  a: 1\n", "jobs:\n  a: {}\n  a: {}\n", ""],
)
def test_unreadable_workflow_fails_closed(origin: Path, text: str) -> None:
    put(origin, {".github/workflows/other.yml": text})
    verdict(gate(origin), 2, "cannot judge")


def test_weakening_of_required_jobs_is_listed(origin: Path) -> None:
    weakened = (
        "on: [push]\njobs:\n  test:\n    if: false\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - uses: actions/checkout@v7\n      - name: Run tests\n        run: 'true'\n"
    )
    put(origin, {CI: weakened})
    verdict(
        gate(origin),
        0,
        "changed on",
        "job test: changed if",
        "job test: changed step Run tests",
        "job isolated-docker: REMOVED",
    )


def test_untrusted_text_cannot_issue_commands(origin: Path) -> None:
    step = '    steps:\n      - name: "x\\n::error::boom ##[warning]y ``` <b>"\n        run: x\n'
    put(
        origin,
        {
            CI: BASE_CI.replace("      - run: docker build .\n", "      - run: a\n")
            + step.replace("    steps:\n", ""),
            ".github/workflows/::error::z.yml": job("other"),
        },
    )
    done = gate(origin)
    verdict(done, 0, "added step")
    summary = (origin.parent / "summary.md").read_text()
    for output in (done.stdout, summary.removeprefix("```\n").removesuffix("```\n")):
        assert "::" not in output
        assert "##[" not in output
        assert "```" not in output
        assert "<b>" not in output


def test_gate_workflow_runs_nothing_from_the_pull_request() -> None:
    workflow = yaml.safe_load(GATE.read_text())
    trigger = workflow[True]  # YAML 1.1 reads `on` as True
    assert list(trigger) == ["pull_request_target"]
    assert trigger["pull_request_target"] == {
        "branches": ["main"],
        "types": ["opened", "synchronize", "reopened", "edited"],
    }
    assert workflow["permissions"] == {"contents": "read"}
    assert list(workflow["jobs"]) == ["workflow-gate"]
    gate_job = workflow["jobs"]["workflow-gate"]
    assert set(gate_job) == {"runs-on", "timeout-minutes", "steps"}
    checkout, uv, run = gate_job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.base.ref }}"
    assert checkout["with"]["persist-credentials"] is False
    assert uv["with"]["enable-cache"] is False
    assert "cache" not in {
        s.get("uses", "").partition("@")[0].split("/")[-1] for s in gate_job["steps"]
    }
    assert "${{" not in run["run"]
    assert "secrets" not in GATE.read_text()
    assert "checkout" not in run["run"]
