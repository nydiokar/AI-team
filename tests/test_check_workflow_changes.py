"""The workflow gate, run through the shell step of workflow-gate.yml on temporary repositories."""

import io
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.quality import check_workflow_changes as gate_script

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
    env.pop("GH_TOKEN", None)  # without a token any API call fails the run
    return subprocess.run(
        ["bash", "-e", "-c", run], cwd=work, env=env, capture_output=True, text=True, check=False
    )


def verdict(done: subprocess.CompletedProcess[str], code: int, *expected: str) -> None:
    assert done.returncode == code, done.stdout + done.stderr
    for text in expected:
        assert text in done.stdout


def test_code_only_change_passes(origin: Path) -> None:
    put(origin, {"src/app.py": "x = 2\n"})
    verdict(gate(origin), 0, "no workflow, action or gate changes")


def test_action_version_bump_passes_and_is_shown(origin: Path) -> None:
    put(origin, {CI: BASE_CI.replace("checkout@v7", "checkout@v8")})
    done = gate(origin)
    verdict(done, 0, "job test: new action version in step actions/checkout")
    assert (
        "new action version in step actions/checkout" in (origin.parent / "summary.md").read_text()
    )


@pytest.mark.parametrize(
    "extra", [".github/dependabot.yml", "docs/x.md", "tests/test_check_workflow_changes.py"]
)
def test_allowlisted_companions_pass(origin: Path, extra: str) -> None:
    put(origin, {CI: BASE_CI + "# c\n", extra: "# changed\n"})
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
    verdict(gate(origin, sha), 0, "no workflow, action or gate changes")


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


def test_untrusted_text_cannot_issue_commands(origin: Path) -> None:
    step = '      - name: "x\\n::error::boom ##[warning]y ``` <b>"\n        run: x\n'
    put(
        origin,
        {
            CI: BASE_CI + step,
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


SLUG: str = "owner/repo"


class Api:
    """Stands in for github_get: reviews in pages, and each login's permission."""

    def __init__(
        self, reviews: list[dict[str, Any]] | None = None, permission: str = "write"
    ) -> None:
        self.reviews = reviews or []
        self.permission = permission
        self.calls: list[str] = []

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        if path.endswith("/permission"):
            return {"permission": self.permission}
        page = int(path.rpartition("=")[2])
        return self.reviews[(page - 1) * 100 : page * 100]


def review(
    head: str, login: str = "second", state: str = "APPROVED", at: int = 1, kind: str = "User"
) -> dict[str, Any]:
    return {
        "user": {"login": login, "type": kind},
        "state": state,
        "commit_id": head,
        "submitted_at": f"2027-01-01T00:00:{at:02d}Z",
    }


def judged(
    origin: Path, monkeypatch: pytest.MonkeyPatch, api: Api, sha: str | None = None
) -> tuple[int, str]:
    monkeypatch.setattr(gate_script, "github_get", api)
    monkeypatch.setenv("GITHUB_REPOSITORY", SLUG)
    code, report = gate_script.judge(origin, "main", sha or commit(origin), "7", "author")
    return code, "\n".join(report)


def with_base(origin: Path, files: dict[str, str | None]) -> None:
    """Put files on main and start the pull request again from there."""
    git(origin, "checkout", "-q", "main")
    put(origin, files)
    commit(origin)
    git(origin, "checkout", "-qB", "pr")


def test_code_only_change_makes_no_api_call(origin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put(origin, {"src/app.py": "x = 2\n"})
    api = Api()
    assert judged(origin, monkeypatch, api)[0] == 0
    assert api.calls == []


def swap(old: str, new: str) -> str:
    assert old in BASE_CI
    return BASE_CI.replace(old, new, 1)


CHECKOUT: str = "      - uses: actions/checkout@v7\n"
RUN_TESTS: str = "      - name: Run tests\n        run: pytest\n"


@pytest.mark.parametrize(
    "ci",
    [
        BASE_CI + "      - run: echo done\n",
        swap("checkout@v7", "checkout@v8.0.1"),
        swap(RUN_TESTS, RUN_TESTS + "      - run: echo done\n"),
        BASE_CI + "  extra:\n    runs-on: x\n    steps: []\n",
        swap("on: [pull_request]", "on:   [pull_request]  # c"),
    ],
)
def test_harmless_change_passes_without_an_api_call(
    origin: Path, monkeypatch: pytest.MonkeyPatch, ci: str
) -> None:
    put(origin, {CI: ci})
    api = Api()
    code, report = judged(origin, monkeypatch, api)
    assert (code, api.calls) == (0, []), report


@pytest.mark.parametrize(
    ("ci", "expected"),
    [
        (swap(RUN_TESTS, ""), "removed step Run tests"),
        (swap("run: pytest", "run: 'true'"), "changed step Run tests"),
        (swap(CHECKOUT + RUN_TESTS, RUN_TESTS + CHECKOUT), "steps reordered"),
        (swap(CHECKOUT, "      - run: echo first\n" + CHECKOUT), "added step echo first"),
        (swap("checkout@v7", "checkout@v6"), "changed step actions/checkout"),
        (swap("checkout@v7", "checkout@main"), "changed step actions/checkout"),
        (swap("checkout@v7", f"checkout@{'a' * 40}"), "changed step actions/checkout"),
        (swap("actions/checkout@v7", "evil/checkout@v8"), "added step evil/checkout"),
        (BASE_CI + "      - uses: some/action@v1\n", "added step some/action"),
        (swap(CHECKOUT, CHECKOUT + "        with: {ref: x}\n"), "changed step"),
        (swap(RUN_TESTS, RUN_TESTS + "        if: false\n"), "changed step Run tests"),
        (swap(RUN_TESTS, RUN_TESTS + "        continue-on-error: true\n"), "changed step"),
        (swap("  test:\n", "  test:\n    if: false\n"), "job test: changed if"),
        (swap("  test:\n", "  test:\n    continue-on-error: true\n"), "continue-on-error"),
        (swap("  test:\n", "  test:\n    env: {A: b}\n"), "job test: changed env"),
        (swap("  test:\n", "  test:\n    container: x\n"), "job test: changed container"),
        (swap("ubuntu-latest", "self-hosted"), "job test: changed runs-on"),
        (swap("ubuntu-latest", "'ubuntu-latest'"), "job test: changed runs-on"),
        (swap("  test:\n", "  test:\n    needs: isolated-docker\n"), "job test: changed needs"),
        (swap("  isolated-docker:", "  other:"), "job isolated-docker: REMOVED"),
        (swap("on: [pull_request]", "on: [push]"), "changed on"),
        (BASE_CI + "permissions: {checks: write}\n", "changed permissions"),
        (BASE_CI + "env: {A: b}\n", "changed env"),
        (BASE_CI + "defaults: {run: {shell: 'true {0}'}}\n", "changed defaults"),
        (BASE_CI + "concurrency: x\n", "changed concurrency"),
        (None, "ci.yml: REMOVED"),
    ],
)
def test_weakening_needs_approval(
    origin: Path, monkeypatch: pytest.MonkeyPatch, ci: str | None, expected: str
) -> None:
    put(origin, {CI: ci})
    sha = commit(origin)
    code, report = judged(origin, monkeypatch, Api(), sha)
    assert code == 1, report
    assert expected in report
    assert f"no valid approval of commit {sha}" in report
    assert "re-runs this job" in report


def test_job_that_a_required_job_needs_is_protected(
    origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lint = "  lint:\n    runs-on: x\n    steps:\n      - run: ruff\n"
    with_base(origin, {CI: swap("  test:\n", "  test:\n    needs: [lint]\n") + lint})
    text = (origin / CI).read_text()
    put(origin, {CI: text.replace("    runs-on: x\n", "    runs-on: x\n    if: false\n")})
    code, report = judged(origin, monkeypatch, Api())
    assert code == 1 and "job lint: changed if" in report


@pytest.mark.parametrize("path", [".github/actions/a/action.yml", ".github/actions/a/run.sh"])
def test_local_action_needs_approval(
    origin: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    put(origin, {path: "x\n"})
    code, report = judged(origin, monkeypatch, Api())
    assert code == 1 and "local actions can run in a required job" in report


def test_called_workflow_of_a_required_job_needs_approval(
    origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = ".github/workflows/called.yml"
    nested = ".github/workflows/nested.yml"
    calls = "on: workflow_call\njobs:\n  c:\n    uses: ./.github/workflows/nested.yml\n"
    caller = f"{BASE_CI}  reuse:\n    uses: ./{called}\n"
    caller = caller.replace("  test:\n", "  test:\n    needs: reuse\n")
    with_base(origin, {CI: caller, called: calls, nested: job("n")})
    put(origin, {nested: job("n") + "# c\n"})
    code, report = judged(origin, monkeypatch, Api())
    assert code == 1 and "a required job calls this workflow" in report


def gate_text() -> str:
    return GATE.read_text()


@pytest.mark.parametrize(
    ("old", "new", "code"),
    [
        ("checkout@v7", "checkout@v8", 0),
        ("# NEVER", "# Never", 0),
        ("timeout-minutes: 5", "timeout-minutes: 50", 1),
        ("--with pyyaml==6.0.5", "--with pyyaml==6.0.4", 1),
        ('--author "$PR_AUTHOR"\n', '--author "$PR_AUTHOR"\n      - run: echo hi\n', 1),
        ("jobs:\n", "jobs:\n  extra:\n    runs-on: x\n", 1),
        ("[ main ]", "[ other ]", 1),
    ],
)
def test_changes_to_the_gate_workflow(
    origin: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str, code: int
) -> None:
    path = ".github/workflows/workflow-gate.yml"
    with_base(origin, {path: gate_text()})
    assert old in gate_text()
    put(origin, {path: gate_text().replace(old, new, 1)})
    got, report = judged(origin, monkeypatch, Api())
    assert got == code, report


@pytest.mark.parametrize("content", ["# new\n", None])
def test_gate_script_alone_needs_approval(
    origin: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    put(origin, {SCRIPT: content, "src/app.py": "x = 2\n"})
    code, report = judged(origin, monkeypatch, Api())
    assert code == 1 and "the gate's own script changed" in report


def weakened(origin: Path) -> str:
    put(origin, {CI: swap("run: pytest", "run: 'true'")})
    return commit(origin)


def test_approval_of_the_head_passes(origin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = weakened(origin)
    api = Api([review(sha), review(sha, state="COMMENTED", at=2)])
    code, report = judged(origin, monkeypatch, api, sha)
    assert code == 0 and "Approved for this commit by second." in report
    assert api.calls == [
        f"repos/{SLUG}/pulls/7/reviews?per_page=100&page=1",
        f"repos/{SLUG}/collaborators/second/permission",
    ]


@pytest.mark.parametrize(
    ("reviews", "permission"),
    [
        ([("old", "second", "APPROVED", "User")], "write"),
        ([("head", "Author", "APPROVED", "User")], "admin"),
        ([("head", "second", "APPROVED", "User")], "read"),
        ([("head", "second", "APPROVED", "User")], "none"),
        ([("head", "bot[bot]", "APPROVED", "Bot")], "write"),
        ([("head", "second", "DISMISSED", "User")], "write"),
        (
            [("head", "second", "APPROVED", "User"), ("head", "second", "DISMISSED", "User")],
            "write",
        ),
        (
            [
                ("head", "second", "APPROVED", "User"),
                ("head", "second", "CHANGES_REQUESTED", "User"),
            ],
            "write",
        ),
        ([("head", "second", "APPROVED", "User"), ("old", "second", "APPROVED", "User")], "write"),
    ],
)
def test_invalid_approval_fails(
    origin: Path,
    monkeypatch: pytest.MonkeyPatch,
    reviews: list[tuple[str, str, str, str]],
    permission: str,
) -> None:
    sha = weakened(origin)
    listed = [
        review(sha if commit_id == "head" else "0" * 40, login, state, at, kind)
        for at, (commit_id, login, state, kind) in enumerate(reviews)
    ]
    code, report = judged(origin, monkeypatch, Api(listed, permission), sha)
    assert code == 1 and "no valid approval" in report


def test_approval_on_a_later_page_counts(origin: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = weakened(origin)
    api = Api([review(sha, "x", "COMMENTED")] * 100 + [review(sha)])
    assert judged(origin, monkeypatch, api, sha)[0] == 0
    assert api.calls[1].endswith("page=2")


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ([{"state": "COMMENTED"}] * 1000, "paging was not finished"),
        ([{"state": "APPROVED", "user": None, "submitted_at": "x"}], "value is missing"),
        ([{}], "value is missing"),
    ],
)
def test_incomplete_answer_fails_closed(
    origin: Path, monkeypatch: pytest.MonkeyPatch, reviews: list[dict[str, Any]], expected: str
) -> None:
    code, report = judged(origin, monkeypatch, Api(reviews), weakened(origin))
    assert code == 2 and "cannot read the approvals" in report and expected in report


def test_api_failure_fails_closed_without_showing_the_token(
    origin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []

    class Opener:
        def open(self, request: Any, timeout: float) -> Any:
            sent.append(request)
            raise urllib.error.HTTPError(request.full_url, 403, "s3cret", {}, io.BytesIO())  # type: ignore[arg-type]

    monkeypatch.setattr(gate_script.urllib.request, "build_opener", lambda *handlers: Opener())
    monkeypatch.setenv("GH_TOKEN", "s3cret")
    monkeypatch.setenv("GITHUB_REPOSITORY", SLUG)
    weakened(origin)
    code, report = gate_script.judge(origin, "main", "HEAD", "7", "author")
    text = "\n".join(report)
    assert code == 2 and "HTTPError 403" in text and "s3cret" not in text
    assert sent[0].full_url.startswith("https://api.github.com/repos/")
    assert sent[0].unredirected_hdrs["Authorization"] == "Bearer s3cret"


def test_shell_step_without_a_token_fails_closed(origin: Path) -> None:
    put(origin, {CI: swap("run: pytest", "run: 'true'")})
    verdict(gate(origin), 2, "cannot read the approvals")


def test_gate_workflow_runs_nothing_from_the_pull_request() -> None:
    workflow = yaml.safe_load(GATE.read_text())
    trigger = workflow[True]  # YAML 1.1 reads `on` as True
    assert list(trigger) == ["pull_request_target"]
    assert trigger["pull_request_target"] == {
        "branches": ["main"],
        "types": ["opened", "synchronize", "reopened", "edited"],
    }
    assert workflow["permissions"] == {"contents": "read", "pull-requests": "read"}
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
    assert " python -I " in run["run"]
    assert run["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "secrets" not in GATE.read_text()
    assert "checkout" not in run["run"]
