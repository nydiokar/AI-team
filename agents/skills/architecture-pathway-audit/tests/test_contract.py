"""Architecture contract checker: deterministic end-state assertions (no project names)."""

import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from contract_check import Contract, check, load_contract, main, scan_python, scan_text  # noqa: E402

PY = '''"""Module doc mentioning old_send."""
from pkg.legacy import old_send
import json

QUERY = "INSERT INTO outbox (a) VALUES (1)"


class Backend:
    def old_send(self, m):
        """Docstring: replaces nothing."""
        return run_legacy_turn(m)

    def send(self, m):
        tool = getattr(self, "old_send")
        return self.old_send(m)


def writer(c):
    c.execute("INSERT INTO outbox (a) VALUES (1)")


def reader(c):
    return c.execute("SELECT * FROM outbox WHERE a = 1").fetchall()
'''


def kinds(occ, token):
    return sorted({o["kind"] for o in occ if o["token"] == token})


class TestScan(unittest.TestCase):
    def test_python_tokens_by_kind(self):
        occ, _acc = scan_python(PY, "m.py")
        self.assertEqual(kinds(occ, "old_send"), ["def", "doc", "import", "ref", "string"])
        lookup = next(n for n, line in enumerate(PY.splitlines(), 1) if "getattr" in line)
        self.assertEqual(
            kinds([o for o in occ if o["line"] == lookup], "old_send"), ["ref", "string"]
        )
        self.assertEqual(kinds(occ, "run_legacy_turn"), ["ref"])
        self.assertEqual(
            kinds(scan_python("def g(a, *, managed=None):\n    pass\n", "g.py")[0], "managed"),
            ["def"],
        )
        # comments are not tokens; the module docstring is 'doc', never a violation by itself
        self.assertTrue(all(o["line"] >= 1 for o in occ))

    def test_python_store_access_with_qualnames(self):
        _occ, acc = scan_python(PY, "m.py")
        got = sorted((a["where"], a["table"], a["mode"]) for a in acc)
        self.assertIn(("m.py::writer", "outbox", "write"), got)
        self.assertIn(("m.py::reader", "outbox", "read"), got)

    def test_text_tokens(self):
        occ = scan_text("Call `old_send` then old_sender.\n", "p.md")
        self.assertEqual(
            [(o["token"], o["line"], o["kind"]) for o in occ if o["token"].startswith("old_")],
            [("old_send", 1, "text"), ("old_sender", 1, "text")],
        )

    def test_unparseable_python_falls_back_to_text(self):
        occ, acc = scan_python("def broken(:\n    old_send()\n", "b.py")
        self.assertEqual(kinds(occ, "old_send"), ["text"])
        self.assertEqual(acc, [])


class TestContract(unittest.TestCase):
    def test_unknown_key_is_rejected(self):
        with self.assertRaises(ValueError):
            Contract.model_validate({"retire": ["x"]})  # typo of 'retired' must not silently pass

    def test_waiver_needs_reason(self):
        with self.assertRaises(ValueError):
            Contract.model_validate({"retired": ["x"], "waivers": [{"match": "x", "path": "a.py"}]})

    def test_load_from_packet_block(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "JOB.md"
            p.write_text(
                "# Job\n```yaml\nstatus: active\n```\n\n```arch-contract\nretired: [old_send]\n```\n",
                encoding="utf-8",
            )
            self.assertEqual(load_contract(p).retired, ["old_send"])
            p.write_text("# Job without contract\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_contract(p)


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


class TestCheckOnGit(unittest.TestCase):
    """Half-done cutover: the old path is removed from one package and left in another."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "agent").mkdir()
        (self.repo / "worker").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "agent" / "a.py").write_text(
            "def old_send(m):\n    return m\n", encoding="utf-8"
        )
        (self.repo / "worker" / "w.py").write_text(
            "from agent.a import old_send\n\ndef run(m):\n    return old_send(m)\n\n"
            'def log(c):\n    c.execute("INSERT INTO events (a) VALUES (1)")\n',
            encoding="utf-8",
        )
        (self.repo / "tests" / "t.py").write_text(
            "from agent.a import old_send\n", encoding="utf-8"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "before")
        self.before = git(self.repo, "rev-parse", "HEAD").strip()
        # the "done" commit: agent side cleaned, worker side left behind
        (self.repo / "agent" / "a.py").write_text("def send(m):\n    return m\n", encoding="utf-8")
        git(self.repo, "commit", "-qam", "cutover agent")
        self.contract = Contract.model_validate(
            {
                "scope": ["agent", "worker"],
                "retired": ["old_send"],
                "stores": {"events": {"writers": ["agent/*"]}},
            }
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_worker_controller_dependency_contract(self) -> None:
        contract_path = Path(__file__).resolve().parents[1] / "contracts" / "agent_inbox.yaml"
        contract = load_contract(contract_path)
        (self.repo / "src/worker").mkdir(parents=True)
        (self.repo / "scripts").mkdir()
        worker = self.repo / "src/worker/example.py"
        worker.write_text("from src.worker.controller_state_client import ControllerStateClient\n")
        entry = self.repo / "worker_main.py"
        entry.write_text("from src.worker.agent import main\n")
        (self.repo / "scripts/example.py").touch()
        git(self.repo, "add", "src/worker/example.py", "worker_main.py", "scripts/example.py")
        clean = check(contract, self.repo, None)
        self.assertTrue(clean["ok"], clean)

        worker.write_text("from src.control.db import MeshDB as Store\n")
        entry.write_text("from src.control.db import get_db\n")
        result = check(contract, self.repo, None)
        self.assertFalse(result["ok"])
        self.assertEqual(
            {violation["file"] for violation in result["violations"]},
            {"src/worker/example.py", "worker_main.py"},
        )

    def test_half_done_cutover_is_reported(self):
        r = check(self.contract, self.repo, "HEAD")
        self.assertFalse(r["ok"])
        names = {(v["rule"], v["file"]) for v in r["violations"]}
        self.assertIn(("retired:old_send", "worker/w.py"), names)
        self.assertNotIn(("retired:old_send", "agent/a.py"), names)  # cleaned side is clean
        self.assertNotIn(("retired:old_send", "tests/t.py"), names)  # out of scope
        self.assertIn(("store:events:writers", "worker/w.py"), names)

    def test_rev_is_read_from_git_not_the_worktree(self):
        r = check(self.contract, self.repo, self.before)
        self.assertIn(
            ("retired:old_send", "agent/a.py"), {(v["rule"], v["file"]) for v in r["violations"]}
        )

    def test_waiver_is_applied_and_reported(self):
        c = Contract.model_validate(
            {
                "scope": ["agent", "worker"],
                "retired": ["old_send"],
                "waivers": [
                    {
                        "match": "retired:old_send",
                        "path": "worker/*",
                        "reason": "removed in follow-up job",
                    }
                ],
            }
        )
        r = check(c, self.repo, "HEAD")
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["waived"]), 2)  # import + call in worker/w.py
        self.assertEqual(r["waived"][0]["reason"], "removed in follow-up job")

    def test_pattern_and_forbidden_store(self):
        c = Contract.model_validate(
            {
                "scope": ["worker"],
                "retired_patterns": ["^old_"],
                "stores": {"events": {"writers": []}},
            }
        )
        rules = {v["rule"] for v in check(c, self.repo, "HEAD")["violations"]}
        self.assertEqual(rules, {"retired_pattern:^old_", "store:events:writers"})

    def test_forbidden_in_area_only(self):
        c = Contract.model_validate(
            {"scope": ["agent", "worker"], "forbidden_in": {"worker": ["^old_send$"]}}
        )
        r = check(c, self.repo, self.before)
        self.assertEqual(
            {(v["rule"], v["file"]) for v in r["violations"]},
            {("forbidden_in:worker:^old_send$", "worker/w.py")},
        )

    def test_forbidden_in_kinds_filter(self):
        (self.repo / "worker" / "m.py").write_text(
            'def f(x):\n    return old_send(x, "old_send refused")\n', encoding="utf-8"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "m")
        c = Contract.model_validate(
            {
                "scope": ["worker"],
                "forbidden_in": {
                    "worker/m.py": [{"pattern": "^old_send$", "kinds": ["def", "ref", "import"]}]
                },
            }
        )
        self.assertEqual([v["kind"] for v in check(c, self.repo, "HEAD")["violations"]], ["ref"])
        with self.assertRaises(ValueError):
            Contract.model_validate(
                {"forbidden_in": {"x": [{"pattern": "a", "kinds": ["comment"]}]}}
            )

    def test_bom_file_is_parsed_as_python(self):
        (self.repo / "agent" / "bom.py").write_bytes(b"\xef\xbb\xbfdef old_send():\n    pass\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "bom")
        r = check(
            Contract.model_validate({"scope": ["agent"], "retired": ["old_send"]}),
            self.repo,
            "HEAD",
        )
        self.assertEqual(r["coverage"]["parse_errors"], [])
        self.assertEqual([v["kind"] for v in r["violations"]], ["def"])

    def test_clean_contract_passes(self):
        c = Contract.model_validate({"scope": ["agent"], "retired": ["old_send"]})
        r = check(c, self.repo, "HEAD")
        self.assertTrue(r["ok"])
        self.assertEqual(r["coverage"]["files"], 1)

    def test_scope_must_cover_each_requested_area(self):
        for scope, exclude in [
            (["agnt"], []),
            (["agent", "agnt"], []),
            (["agent", "worker"], ["worker"]),
        ]:
            with self.subTest(scope=scope, exclude=exclude):
                c = Contract.model_validate(
                    {"scope": scope, "exclude": exclude, "retired": ["retired_name"]}
                )
                result = check(c, self.repo, "HEAD")
                self.assertFalse(result["ok"])
                self.assertEqual(result["status"], "incomplete")

    def test_forbidden_area_outside_effective_scope_is_incomplete(self):
        c = Contract.model_validate(
            {"scope": ["agent"], "forbidden_in": {"worker": ["^old_send$"]}}
        )
        self.assertEqual(check(c, self.repo, "HEAD")["status"], "incomplete")

    def test_skips_and_tokenless_syntax_error_do_not_pass(self):
        (self.repo / "agent" / "broken.py").write_text("(")
        (self.repo / "agent" / "binary.py").write_bytes(b"\0abc")
        (self.repo / "agent" / "oversized.py").write_bytes(b" " * 2_000_001)
        c = Contract.model_validate({"scope": ["agent"], "stores": {"events": {"writers": []}}})
        result = check(c, self.repo, None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["coverage"]["parse_errors"], ["agent/broken.py"])
        self.assertEqual(result["coverage"]["skipped"], ["agent/binary.py", "agent/oversized.py"])

    def test_failed_cli_replaces_previous_clean_report(self):
        import json

        contract_path, output = self.repo / "contract.yaml", self.repo / "result.json"
        contract_path.write_text("scope: [agent]\nretired: [old_send]\n")
        args = ["--contract", str(contract_path), "--repo", str(self.repo), "--json", str(output)]
        self.assertEqual(main(args), 0)
        self.assertTrue(json.loads(output.read_text())["ok"])
        self.assertEqual(main(args + ["--rev", "does-not-exist"]), 2)
        result = json.loads(output.read_text())
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")

    def test_worktree_report_cannot_supply_its_own_retired_token(self):
        import json

        contract_path, output = self.repo / "contract.yaml", self.repo / "agent" / "result.json"
        contract_path.write_text("scope: [agent]\nretired: [pending]\n")
        args = ["--contract", str(contract_path), "--repo", str(self.repo), "--json", str(output)]
        self.assertEqual(main(args), 0)
        result = json.loads(output.read_text())
        self.assertEqual(result["coverage"]["generated_report"], "agent/result.json")
        self.assertEqual(result["coverage"]["files"], 1)

    def test_store_check_has_execution_and_declaration_provenance(self):
        (self.repo / "agent" / "reader.py").write_text(
            "SELECTOR = 'SELECT id FROM main.\"events\"'\n"
            "def run(conn, statement):\n    conn.execute(SELECTOR)\n    conn.execute(statement)\n",
        )
        c = Contract.model_validate({"scope": ["agent"], "stores": {"events": {"readers": []}}})
        result = check(c, self.repo, None)
        self.assertEqual([v["line"] for v in result["violations"]], [3])
        self.assertEqual(result["violations"][0]["declaration_lines"], [1])
        self.assertEqual(result["coverage"]["sql_limitations"][0]["line"], 4)


class TestAliasedExecution(unittest.TestCase):
    """A reader ban must hold when the execute method is renamed or passed on."""

    QUERY = 'Q = "SELECT * FROM agent_inbox"\n'

    def run_source(self, source):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            git(repo, "init", "-q")
            (repo / "m.py").write_text(source, encoding="utf-8")
            contract = Contract.model_validate(
                {"scope": ["m.py"], "stores": {"agent_inbox": {"readers": ["owner.py"]}}}
            )
            return check(contract, repo, None)

    def rules(self, source):
        return sorted({v["rule"] for v in self.run_source(source)["violations"]})

    def test_aliased_and_passed_execute_is_rejected(self):
        for body in (
            "def f(c):\n    e = c.execute\n    e(Q)\n",
            "def f(c):\n    e = c.executemany\n    again = e\n    again(Q, [])\n",
            "def f(c):\n    c.executescript(Q)\n    e = c.executescript\n    e(Q)\n",
            "def f(c):\n    e: object = c.execute\n    e(sql=Q)\n",
            "def f(c):\n    (e := c.execute)(Q)\n    e(Q)\n",
            "def f(c):\n    e, other = c.execute, 1\n    e(Q)\n",
            "def f(c):\n    getattr(c, 'execute')(Q)\n",
            "def f(c):\n    e = c.execute\n    def g():\n        e(Q)\n    g()\n",
            "def f(c):\n    run(lambda: c.execute(Q))\n",
            "async def f(c):\n    await asyncio.to_thread(c.execute, Q)\n",
            "def f(c):\n    e = c.execute\n    partial(e, Q)()\n",
            "import db\ne = db.conn.execute\ndef f():\n    e(Q)\n",
        ):
            with self.subTest(body=body):
                self.assertEqual(self.rules(self.QUERY + body), ["store:agent_inbox:readers"])

    def test_legitimate_near_matches_are_accepted(self):
        for body in (
            "def f(c):\n    e = c.execute\n    e('SELECT * FROM other')\n",
            "def f(c):\n    e = c.fetchall\n    e(Q)\n",
            "def f(c, e):\n    e(Q)\n",
            "def f(c):\n    e = c.execute\n    e('SELECT 1')\ndef g(e):\n    e(Q)\n",
            "def f(run):\n    run(Q)\n",
        ):
            with self.subTest(body=body):
                result = self.run_source(self.QUERY + body)
                self.assertEqual(result["status"], "pass", result["analysis_errors"])

    def test_unresolved_indirect_execution_is_a_coverage_error_not_a_violation(self):
        for body in (
            "def f(c, q):\n    e = c.execute\n    e(q)\n",
            "def f(c):\n    return c.execute\n",
            "def f(c):\n    register(c.execute)\n",
            "def f(c):\n    register(callback=c.execute)\n",
            "def f(self, c):\n    self.run = c.execute\n",
            "class A:\n    run = conn.execute\n",
            "run = conn.execute\n",
        ):
            with self.subTest(body=body):
                result = self.run_source(body)
                self.assertEqual((result["status"], result["violations"]), ("incomplete", []))
                self.assertIn("unresolved indirect SQL: m.py:", result["analysis_errors"][0])

    def test_constant_declared_below_the_function_is_still_resolved(self):
        for body in (
            "def f(c):\n    c.execute(Q)\n",
            "def f(c):\n    e = c.execute\n    e(Q)\n",
            "async def f(c):\n    await asyncio.to_thread(c.execute, Q)\n",
            "class A:\n    def f(self, c):\n        c.execute(Q)\n",
        ):
            with self.subTest(body=body):
                self.assertEqual(self.rules(body + self.QUERY), ["store:agent_inbox:readers"])

    def test_lambda_parameter_does_not_hide_a_constant_outside_the_lambda(self):
        for source in (
            self.QUERY + "def f(c, xs):\n    sorted(xs, key=lambda Q: Q)\n    c.execute(Q)\n",
            self.QUERY + "key = lambda Q: Q\ndef f(c):\n    c.execute(Q)\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.rules(source), ["store:agent_inbox:readers"])
        inside = self.run_source(self.QUERY + "def f(c):\n    run(lambda Q: c.execute(Q))\n")
        self.assertEqual(len(inside["coverage"]["sql_limitations"]), 1)

    def assert_listed_unresolved(self, source, lines):
        result = self.run_source(source)
        self.assertEqual(result["violations"], [])
        self.assertEqual([x["line"] for x in result["coverage"]["sql_limitations"]], lines)

    def test_module_constant_rebound_to_another_table_is_listed_not_dropped(self):
        rebound = self.QUERY + 'def f(c):\n    c.execute(Q)\nQ = "SELECT * FROM other"\n'
        self.assert_listed_unresolved(rebound, [3])
        aliased = rebound.replace("c.execute(Q)", "e = c.execute\n    e(Q)")
        self.assertEqual(self.run_source(aliased)["status"], "incomplete")

    def test_bindings_inside_one_function_body_are_ordered(self):
        local = '    Q = "SELECT * FROM agent_inbox"\n'
        before = "def f(c):\n" + local + "    c.execute(Q)\n"
        self.assertEqual(self.rules(before), ["store:agent_inbox:readers"])
        self.assert_listed_unresolved("def f(c):\n    c.execute(Q)\n" + local, [2])
        # A local assignment shadows the module constant for the whole body.
        self.assert_listed_unresolved(self.QUERY + "def f(c):\n    c.execute(Q)\n" + local, [3])
        self.assert_listed_unresolved(before + '    Q = "SELECT * FROM other"\n', [3])

    def test_class_level_constant(self):
        constant = 'class A:\n    Q = "SELECT * FROM agent_inbox"\n'
        self.assertEqual(
            self.rules(constant + "    conn.execute(Q)\n"), ["store:agent_inbox:readers"]
        )
        method = constant + "    def f(self, c):\n        c.execute(self.Q)\n"
        self.assertEqual(self.rules(method), ["store:agent_inbox:readers"])

    def test_indirect_coverage_error_is_bounded(self):
        result = self.run_source("def f(c):\n" + "    register(c.execute)\n" * 200)
        self.assertEqual(result["status"], "incomplete")
        (error,) = result["analysis_errors"]
        self.assertEqual(error.count("m.py:"), 25)
        self.assertTrue(error.endswith(" +175 more"))

    def test_direct_dynamic_sql_stays_listed_without_failing(self):
        result = self.run_source("def f(c, q):\n    c.execute(q)\n")
        self.assertEqual(result["status"], "pass")
        self.assertEqual(len(result["coverage"]["sql_limitations"]), 1)

    def test_oversized_source_is_a_coverage_error(self):
        result = self.run_source("#" * 2_000_001)
        self.assertEqual((result["status"], result["violations"]), ("incomplete", []))

    def test_default_text_output_names_unresolved_sites_within_a_bound(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            git(repo, "init", "-q")
            (repo / "m.py").write_text(
                "def f(c, q):\n" + "    c.execute(q)\n" * 200, encoding="utf-8"
            )
            (repo / "c.yaml").write_text(
                "scope: [m.py]\nstores: {agent_inbox: {readers: [owner.py]}}\n", encoding="utf-8"
            )
            out = io.StringIO()
            with redirect_stdout(out):
                code = main(["--contract", str(repo / "c.yaml"), "--repo", d, "--per-rule", "3"])
            self.assertEqual(code, 0)
            self.assertIn("200 unresolved SQL sites", out.getvalue())
            self.assertIn("m.py:2,3,4 +197 more", out.getvalue())


if __name__ == "__main__":
    unittest.main()
