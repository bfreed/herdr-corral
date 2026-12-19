"""Herdr Desktop frontend: Corral through herdr-core (hc), against a fake core
and real git repositories."""
import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))

import hwt

GIT = ("-c", "user.email=t@example.invalid", "-c", "user.name=T", "-c", "commit.gpgsign=false")


class FakeCore:
    """Just enough of `hc` for HerdrCore: terminals with labels, cwd and a foreground."""
    BINARY = "hc-fake"

    def __init__(self):
        self.terms: dict[str, dict] = {}
        self.sent: list[tuple[str, str]] = []
        self.killed: list[str] = []
        self._real_run = hwt.run

    def add(self, cwd, labels, foreground=None, status=None):
        address = f"t{len(self.terms) + len(self.killed) + 1}"
        self.terms[address] = {"address": address, "cwd": str(cwd), "labels": dict(labels),
                               "created_ms": len(self.terms) + len(self.killed),
                               "foreground": {"name": foreground or "bash", "cwd": str(cwd)},
                               "status": status, "argv": ["bash"]}
        return address

    def run(self, argv, **kwargs):
        if argv[0] != self.BINARY:
            return self._real_run(argv, **kwargs)
        verb, rest = argv[1], [a for a in argv[2:] if a != "--json"]
        out = {}
        if verb == "ls":
            wanted = [rest[i + 1] for i, a in enumerate(rest) if a == "--label"]
            out = {"terminals": [{"address": a} for a, t in self.terms.items()
                                 if all(t["labels"].get(w.split("=", 1)[0]) == w.split("=", 1)[1]
                                        for w in wanted)]}
        elif verb == "get":
            out = self.terms[rest[0]]
        elif verb == "run":
            split = rest.index("--") if "--" in rest else len(rest)
            opts, program = rest[:split], rest[split + 1:]
            labels = dict(opts[i + 1].split("=", 1) for i, a in enumerate(opts) if a == "--label")
            address = self.add(opts[opts.index("--cwd") + 1], labels)
            self.terms[address]["argv"] = program or ["bash"]
            out = {"address": address}
        elif verb == "label":
            key, value = rest[1].split("=", 1)
            self.terms[rest[0]]["labels"][key] = value
        elif verb == "kill":
            self.terms.pop(rest[0])
            self.killed.append(rest[0])
        elif verb == "send":
            self.sent.append((rest[0], rest[1]))
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

    def space_of(self, space):
        return [t for t in self.terms.values() if t["labels"].get("herdr.space") == space]


class DesktopTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repos" / "demo"
        self.repo.mkdir(parents=True)
        hwt.git(self.repo.parent, "init", "-q", "-b", "main", str(self.repo))
        (self.repo / "f").write_text("x")
        hwt.git(self.repo, "add", "f")
        hwt.git(self.repo, *GIT, "commit", "-q", "-m", "c")
        # A remote-tracking base and default branch, without a real remote.
        hwt.git(self.repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
        hwt.git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        self.worktrees = self.root / "wts"
        self.worktrees.mkdir()
        self.state = self.root / "state"
        self.core = FakeCore()
        patcher = mock.patch.object(hwt, "run", side_effect=self.core.run)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.herdr = hwt.HerdrCore(FakeCore.BINARY)

    def tearDown(self):
        self.tmp.cleanup()

    def cfg(self, **repo):
        return {"canonical_root": str(self.root / "repos"), "worktree_root": str(self.worktrees),
                "remote_host": "box.example", "agent_kind": "claude",
                "repositories": {"demo": {"path": str(self.repo), "mode": "worktree",
                                          "base_branch": "origin/develop", "fetch": False,
                                          "start_agent": True, **repo}}}


class NewWorktreeTests(DesktopTestCase):
    def new(self, branch="feature/x"):
        args = type("Args", (), {"branch": branch, "base": None, "repo": str(self.repo),
                                 "background": True, "config": Path("/nonexistent")})()
        out = io.StringIO()
        with mock.patch.object(hwt.sys, "stdin", mock.Mock(isatty=lambda: False)), \
             contextlib.redirect_stdout(out):
            hwt.cmd_new(args, self.cfg(), self.state, self.herdr)
        return json.loads(out.getvalue())

    def test_new_worktree_is_one_space_with_named_agent_shell_and_server_tabs(self):
        result = self.new()
        checkout = Path(result["worktree"])
        self.assertEqual(hwt.git(checkout, "branch", "--show-current").stdout.strip(), "feature/x")
        self.assertTrue(hwt.is_within(checkout, self.worktrees / "demo"))
        terms = self.core.space_of(result["workspace_id"])
        self.assertEqual(len(terms), len(self.core.terms), "every terminal is in the new space")
        self.assertEqual(sorted(t["labels"]["corral.tab"] for t in terms), ["agent", "server", "shell"])
        self.assertEqual(len({t["labels"]["herdr.tab"] for t in terms}), 3)
        self.assertEqual(result["tabs"], {t["labels"]["corral.tab"]: t["labels"]["herdr.tab"] for t in terms})
        self.assertTrue(all(Path(t["cwd"]) == checkout for t in terms))

    def test_shell_and_server_tabs_get_the_leased_port_and_the_agent_starts(self):
        result = self.new()
        by_label = {t["labels"]["corral.tab"]: t for t in self.core.space_of(result["workspace_id"])}
        for label in ("shell", "server"):
            argv = by_label[label]["argv"]
            if os.name == "nt":  # PowerShell sets them (hc run has no --env)
                self.assertEqual(argv[-2], "-Command")
                self.assertIn(f"${{env:PORT}} = '{result['port']}'", argv[-1])
                self.assertIn(f"${{env:HWT_REMOTE_URL}} = 'http://box.example:{result['port']}'", argv[-1])
                continue
            self.assertEqual(argv[0], "env")
            self.assertIn(f"PORT={result['port']}", argv)
            self.assertIn(f"HWT_REMOTE_URL=http://box.example:{result['port']}", argv)
        self.assertEqual(self.core.sent, [(by_label["agent"]["address"], "claude")])

    def test_no_space_is_made_for_the_main_checkout(self):
        self.new()
        self.assertFalse(any(Path(t["cwd"]) == self.repo for t in self.core.terms.values()))


class NewWorktreeAgentFlagTests(DesktopTestCase):
    """`hwt new --agent/--model/--effort/--agent-args`: what gets typed into the agent tab."""

    def new(self, *flags, branch="feature/x", agent_kind="claude", **repo):
        args = hwt.parser().parse_args(["new", branch, "--repo", str(self.repo), "--background", *flags])
        args.config = Path("/nonexistent")
        cfg = {**self.cfg(**repo), "agent_kind": agent_kind}
        out = io.StringIO()
        with mock.patch.object(hwt.sys, "stdin", mock.Mock(isatty=lambda: False)), \
             contextlib.redirect_stdout(out):
            hwt.cmd_new(args, cfg, self.state, self.herdr)
        return json.loads(out.getvalue())

    def typed(self):
        return [text for _, text in self.core.sent]

    @staticmethod
    def command(kind, *args):
        # Quoted for this platform's shell; the quoting itself is pinned in
        # QuotingTests below and in test_windows.py.
        return " ".join([kind, *map(hwt.shell_quote, args)])

    def assert_nothing_was_created(self, branch="feature/x"):
        self.assertEqual(self.core.terms, {}, "no space or tab")
        self.assertEqual(self.core.sent, [])
        self.assertEqual(hwt.git(self.repo, "branch", "--list", branch).stdout.strip(), "")
        self.assertEqual(list(self.worktrees.iterdir()), [], "no worktree folder")

    def test_without_the_flags_the_configured_agent_is_typed_as_before(self):
        result = self.new()
        by_label = {t["labels"]["corral.tab"]: t for t in self.core.space_of(result["workspace_id"])}
        self.assertEqual(self.core.sent, [(by_label["agent"]["address"], "claude")])

    def test_model_and_effort_become_each_harness_own_flags(self):
        cases = {"claude": ("--model", "opus", "--effort", "high"),
                 "agy": ("--model", "opus", "--effort", "high"),
                 "grok": ("--model", "opus", "--effort", "high"),
                 "codex": ("-m", "opus", "-c", "model_reasoning_effort=high")}
        for kind, expected in cases.items():
            with self.subTest(kind=kind):
                self.core.sent.clear()
                self.new("--agent", kind, "--model", "opus", "--effort", "high", branch=f"flags/{kind}")
                self.assertEqual(self.typed(), [self.command(kind, *expected)])

    def test_model_or_effort_alone(self):
        self.new("--model", "sonnet", branch="only/model")
        self.new("--agent", "codex", "--effort", "low", branch="only/effort")
        self.assertEqual(self.typed(), [self.command("claude", "--model", "sonnet"),
                                        self.command("codex", "-c", "model_reasoning_effort=low")])

    def test_agent_replaces_the_configured_kind_for_this_worktree(self):
        self.new("--agent", "codex")
        self.assertEqual(self.typed(), ["codex"])

    def test_agent_args_follow_the_model_and_effort_flags(self):
        self.new("--model", "opus", "--agent-args", '--verbose --add-dir "/tmp/my dir"')
        self.assertEqual(self.typed(), [self.command(
            "claude", "--model", "opus", "--verbose", "--add-dir", "/tmp/my dir")])

    def test_agent_none_starts_no_agent_in_a_repository_that_starts_one(self):
        for index, spelling in enumerate(("none", "None", " NONE ")):
            with self.subTest(spelling=spelling):
                result = self.new("--agent", spelling, branch=f"quiet/{index}")
                labels = sorted(t["labels"]["corral.tab"] for t in self.core.space_of(result["workspace_id"]))
                self.assertEqual(labels, ["agent", "server", "shell"])
        self.assertEqual(self.core.sent, [])

    def test_agent_none_cannot_be_combined_with_flags_for_an_agent(self):
        for flags in (("--model", "opus"), ("--effort", "high"), ("--agent-args", "--verbose x"),
                      ("--agent-args", "")):
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(hwt.WorkflowError, f"--agent none.*{flags[0]}"):
                    self.new("--agent", "none", *flags)
                self.assert_nothing_was_created()

    def test_an_explicit_agent_starts_where_start_agent_is_false(self):
        self.new(branch="off/default", start_agent=False)
        self.assertEqual(self.core.sent, [], "start_agent = false still starts none by itself")
        self.new("--agent", "codex", "--model", "gpt", branch="off/explicit", start_agent=False)
        self.assertEqual(self.typed(), [self.command("codex", "-m", "gpt")])

    def test_flags_for_an_agent_that_will_not_start_are_refused(self):
        for flags in (("--model", "opus"), ("--effort", "high"), ("--agent-args", "--verbose x")):
            with self.subTest(flags=flags):
                with self.assertRaisesRegex(hwt.WorkflowError, "start_agent = false.*--agent <kind>"):
                    self.new(*flags, start_agent=False)
                self.assert_nothing_was_created()

    def test_an_unknown_harness_refuses_model_and_effort_but_takes_agent_args(self):
        for kind in ("opencode", "my-agent"):
            for flags in (("--model", "opus"), ("--effort", "high")):
                with self.subTest(kind=kind, flags=flags):
                    with self.assertRaisesRegex(hwt.WorkflowError, f"{kind}.*--agent-args"):
                        self.new("--agent", kind, *flags)
                    self.assert_nothing_was_created()
        with self.assertRaisesRegex(hwt.WorkflowError, "hermes.*--agent-args"):
            self.new("--model", "opus", agent_kind="hermes")
        self.assert_nothing_was_created()
        self.new("--agent", "opencode", "--agent-args", "--model anthropic/opus --continue x")
        self.assertEqual(self.typed(), [self.command(
            "opencode", "--model", "anthropic/opus", "--continue", "x")])

    def test_empty_values_are_refused(self):
        for flag in ("--agent", "--model", "--effort"):
            for value in ("", "   "):
                with self.subTest(flag=flag, value=value):
                    with self.assertRaisesRegex(hwt.WorkflowError, f"{flag} needs a value"):
                        self.new(flag, value)
                    self.assert_nothing_was_created()

    def test_badly_quoted_agent_args_are_refused(self):
        with self.assertRaisesRegex(hwt.WorkflowError, "--agent-args is not quoted correctly"):
            self.new("--agent-args", '--add-dir "/tmp/my dir')
        self.assert_nothing_was_created()

    def test_empty_agent_args_add_nothing(self):
        self.new("--agent-args", "")
        self.assertEqual(self.typed(), ["claude"])

    def test_reopening_the_worktree_starts_the_same_agent_until_it_is_removed(self):
        # FakeCore's agent tab always shows a shell, as after the agent was quit.
        cfg = self.cfg()
        chosen = self.new("--agent", "codex", "--model", "gpt", branch="keep/codex")
        quiet = self.new("--agent", "none", branch="keep/none")
        self.core.sent.clear()
        for result in (chosen, quiet):
            hwt.bootstrap(cfg, self.state, Path(result["worktree"]), result["workspace_id"], self.herdr)
        self.assertEqual(self.typed(), [self.command("codex", "-m", "gpt")])
        self.core.sent.clear()
        for result in (chosen, quiet):
            hwt.release_port(self.state, result["worktree"])
            hwt.bootstrap(cfg, self.state, Path(result["worktree"]), result["workspace_id"], self.herdr)
        self.assertEqual(self.typed(), ["claude", "claude"])


class QuotingTests(DesktopTestCase):
    def test_posix_arguments_are_typed_as_single_shell_words(self):
        awkward = ["--model", "my model", "--append-system-prompt", "it's $HOME; rm -rf * `id` \"q\"", ""]
        with mock.patch.object(hwt, "WINDOWS", False):
            self.herdr.start_agent("t1", "hwt-1", "claude", awkward)
        (pane, text), = self.core.sent
        self.assertEqual(pane, "t1")
        self.assertEqual(text, "claude --model 'my model' --append-system-prompt "
                               "'it'\"'\"'s $HOME; rm -rf * `id` \"q\"' ''")
        self.assertEqual(shlex.split(text), ["claude", *awkward])

    def test_plain_posix_arguments_stay_bare(self):
        with mock.patch.object(hwt, "WINDOWS", False):
            self.herdr.start_agent("t1", "hwt-1", "codex", ["-m", "gpt-5.1", "-c", "model_reasoning_effort=high"])
        self.assertEqual(self.core.sent, [("t1", "codex -m gpt-5.1 -c model_reasoning_effort=high")])

    def test_no_arguments_types_only_the_kind(self):
        for args in ((), (None,), ([],)):
            self.core.sent.clear()
            self.herdr.start_agent("t1", "hwt-1", "claude", *args)
            self.assertEqual(self.core.sent, [("t1", "claude")])


class SpaceMappingTests(DesktopTestCase):
    def test_space_maps_to_the_deepest_checkout_its_terminals_are_in(self):
        nested = self.repo / ".wts" / "wt"
        hwt.git(self.repo, "worktree", "add", "-q", "-b", "wt", str(nested))
        (nested / "src").mkdir()
        self.core.add(nested / "src", {"herdr.space": "spWT", "herdr.tab": "tb1"})
        self.core.add(self.repo, {"herdr.space": "spMAIN", "herdr.tab": "tb2"})
        items = {Path(i["path"]).resolve(): i for i in self.herdr.worktrees(self.repo)}
        self.assertEqual(items[nested.resolve()]["workspace_id"], "spWT")
        self.assertTrue(items[nested.resolve()]["is_linked_worktree"])
        self.assertEqual(items[self.repo]["workspace_id"], "spMAIN")
        self.assertFalse(items[self.repo]["is_linked_worktree"])

    def test_a_space_whose_shell_started_at_home_is_found_by_its_live_folder(self):
        address = self.core.add(self.root, {"herdr.space": "spA", "herdr.tab": "tb1"})
        self.core.terms[address]["foreground"]["cwd"] = str(self.repo)
        self.assertEqual(hwt.find_workspace_for_path(self.herdr, self.repo), "spA")

    def test_unlabelled_terminals_are_not_spaces(self):
        self.core.add(self.repo, {})
        self.assertIsNone(hwt.find_workspace_for_path(self.herdr, self.repo))


class RemoveWorktreeTests(DesktopTestCase):
    def setUp(self):
        super().setUp()
        self.checkout = self.worktrees / "demo" / "wt"
        hwt.git(self.repo, "worktree", "add", "-q", "-b", "wt", str(self.checkout))
        self.mine = self.core.add(self.checkout, {"herdr.space": "spWT", "herdr.tab": "tb1"})
        self.other = self.core.add(self.repo, {"herdr.space": "spMAIN", "herdr.tab": "tb2"})

    def test_removal_ends_only_its_space_and_deletes_the_checkout(self):
        self.herdr.remove_worktree(self.repo, "spWT", self.checkout, force=False)
        self.assertFalse(self.checkout.exists())
        self.assertEqual(self.core.killed, [self.mine])
        self.assertIn(self.other, self.core.terms)

    def test_its_terminals_end_before_git_removes_the_checkout(self):
        # On Windows their shells hold the folder: git can't delete it while they run.
        at_removal = []
        real = hwt.remove_checkout
        with mock.patch.object(hwt, "remove_checkout",
                               side_effect=lambda *a: (at_removal.extend(self.core.killed), real(*a))):
            self.herdr.remove_worktree(self.repo, "spWT", self.checkout, force=False)
        self.assertEqual(at_removal, [self.mine])
        self.assertFalse(self.checkout.exists())

    def test_the_terminal_hwt_runs_in_ends_last(self):
        tab = self.core.add(self.checkout, {"herdr.space": "spWT", "herdr.tab": "tb3"})
        at_removal = []
        real = hwt.remove_checkout
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": self.mine}), \
                mock.patch.object(hwt, "remove_checkout",
                                  side_effect=lambda *a: (at_removal.extend(self.core.killed), real(*a))):
            self.herdr.remove_worktree(self.repo, "spWT", self.checkout, force=False)
        self.assertEqual(at_removal, [tab])
        # Not yet: the cleanup still has the branch, its remote copy and the lease to delete.
        self.assertEqual(self.core.killed, [tab])
        self.herdr.end_own_terminals()
        self.assertEqual(self.core.killed, [tab, self.mine])
        self.herdr.end_own_terminals()
        self.assertEqual(self.core.killed, [tab, self.mine], "once")

    def test_hwt_ends_its_own_terminal_after_the_whole_command(self):
        order = []

        class Core:
            desktop = True
            def __init__(self, *a): pass
            def end_own_terminals(self): order.append("own terminal ended")

        def cleanup(args, cfg, state, herdr):
            order.append("branch, remote branch and lease deleted")
            print("{}")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(hwt, "load_config", return_value={"repositories": {}}), \
                mock.patch.object(hwt, "runtime_state_dir", return_value=Path(tmp)), \
                mock.patch.object(hwt, "HerdrCore", Core), \
                mock.patch.object(hwt, "cmd_cleanup", side_effect=cleanup), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(hwt.main(["--frontend", "desktop", "cleanup", "wt"]), 0)
        self.assertEqual(order, ["branch, remote branch and lease deleted", "own terminal ended"])
        self.assertEqual(out.getvalue(), "{}\n")

    def test_a_failed_command_keeps_hwts_own_terminal(self):
        class Core:
            desktop = True
            def __init__(self, *a): pass
            def end_own_terminals(self): raise AssertionError("its error must stay readable")

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(hwt, "load_config", return_value={"repositories": {}}), \
                mock.patch.object(hwt, "runtime_state_dir", return_value=Path(tmp)), \
                mock.patch.object(hwt, "HerdrCore", Core), \
                mock.patch.object(hwt, "cmd_cleanup", side_effect=hwt.WorkflowError("refused")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(hwt.main(["--frontend", "desktop", "cleanup", "wt"]), 2)

    def test_closing_a_space_ends_its_terminals_but_not_hwts_own(self):
        self.herdr.call("workspace", "close", "spWT")
        self.assertEqual(self.core.killed, [self.mine])
        self.assertIn(self.other, self.core.terms)
        mine = self.core.add(self.checkout, {"herdr.space": "spWT2", "herdr.tab": "tb4"})
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": mine}):
            with self.assertRaisesRegex(hwt.WorkflowError, "hwt runs in that space"):
                self.herdr.call("workspace", "close", "spWT2")
        self.assertIn(mine, self.core.terms)

    def test_a_refused_removal_leaves_the_space_running(self):
        (self.checkout / "f").write_text("changed")
        with self.assertRaises(hwt.WorkflowError):
            self.herdr.remove_worktree(self.repo, "spWT", self.checkout, force=False)
        self.assertTrue(self.checkout.exists())
        self.assertEqual(self.core.killed, [])


class AgentDetectionTests(DesktopTestCase):
    def test_a_reported_status_or_a_non_shell_program_is_an_agent(self):
        self.assertTrue(self.herdr.has_agent(self.core.add(self.repo, {}, status={"state": "idle"})))
        self.assertTrue(self.herdr.has_agent(self.core.add(self.repo, {}, foreground="claude")))
        self.assertFalse(self.herdr.has_agent(self.core.add(self.repo, {}, foreground="zsh")))


class InfoTests(DesktopTestCase):
    def info(self, folder, cfg):
        args = type("Args", (), {"folder": str(folder), "frontend": "desktop"})()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hwt.cmd_info(args, cfg, self.state)
        return json.loads(out.getvalue())

    def test_unconfigured_repository_suggests_the_remotes_default_branch(self):
        cfg = self.cfg()
        cfg["repositories"] = {}
        info = self.info(self.repo, cfg)
        self.assertIsNone(info["repository"])
        self.assertEqual(info["suggested_base"], "origin/develop")
        self.assertIn("origin/develop", info["base_candidates"])
        self.assertTrue(info["under_root"])

    def test_from_inside_a_worktree_it_reports_the_repository_and_each_lease(self):
        checkout = self.worktrees / "demo" / "wt"
        hwt.git(self.repo, "worktree", "add", "-q", "-b", "wt", str(checkout))
        hwt.allocate_port(self.state, str(checkout), 4150, 4150)
        (checkout / "sub").mkdir()
        info = self.info(checkout / "sub", self.cfg())
        self.assertEqual(info["repository"], "demo")
        self.assertTrue(info["linked"])
        self.assertEqual(Path(info["main"]), self.repo)
        self.assertEqual(info["branch"], "wt")
        rows = {Path(w["path"]).resolve(): w for w in info["worktrees"]}
        self.assertEqual(rows[checkout.resolve()]["port"], 4150)
        self.assertEqual(rows[checkout.resolve()]["dev_url"], "http://box.example:4150")
        self.assertTrue(rows[self.repo]["main"])
        self.assertIsNone(rows[self.repo]["port"])

    def test_a_folder_outside_git_says_so(self):
        info = self.info(self.root, self.cfg())
        self.assertFalse(info["git"])

    def test_it_points_the_panel_at_the_panel_files_this_install_ships(self):
        panel = self.info(self.root, self.cfg())["panel"]
        self.assertEqual(panel["version"], hwt.__version__)
        self.assertIn("main.js", panel["files"])
        self.assertIn("mod.json", panel["files"])
        self.assertTrue((Path(panel["dir"]) / "main.js").read_text(encoding="utf-8").startswith("// Corral panel"))


class PanelVersionTests(unittest.TestCase):
    def test_the_panel_ships_as_the_same_version_as_hwt(self):
        # The panel updates itself when a machine's Corral is newer than it is.
        source = (Path(hwt.__file__).parent / hwt.PANEL_DIR / "main.js").read_text(encoding="utf-8")
        self.assertIn(f'const VERSION = "{hwt.__version__}";', source)


class AddTests(DesktopTestCase):
    def add(self, path, base=None, repositories=None):
        config = self.root / "config" / "config.toml"
        config.parent.mkdir(exist_ok=True)
        # as_posix: a Windows path's backslashes are escapes in a TOML string.
        config.write_text(f'canonical_root = "{(self.root / "repos").as_posix()}"\n'
                          f'worktree_root = "{self.worktrees.as_posix()}"\n')
        cfg = hwt.load_config(config)
        cfg["repositories"] = repositories or {}
        args = type("Args", (), {"path": str(path), "base": base, "config": config})()
        with contextlib.redirect_stdout(io.StringIO()):
            hwt.cmd_add(args, cfg, self.state)
        return hwt.load_config(config)["repositories"]

    def test_adds_the_repository_with_the_remotes_default_branch(self):
        repo = self.add(self.repo)["demo"]
        self.assertEqual(Path(repo["path"]), self.repo)
        self.assertEqual(repo["base_branch"], "origin/develop")
        self.assertEqual(repo["mode"], "worktree")
        self.assertTrue(hwt.repo_is_unconfigured(repo), "defaults only, so hwt init still offers itself")

    def test_refuses_what_cleanup_could_not_verify_against(self):
        with self.assertRaisesRegex(hwt.WorkflowError, "remote-tracking"):
            self.add(self.repo, base="develop")
        with self.assertRaisesRegex(hwt.WorkflowError, "no such ref"):
            self.add(self.repo, base="origin/nope")

    def test_refuses_a_linked_worktree_and_a_second_entry(self):
        checkout = self.root / "repos" / "wt"
        hwt.git(self.repo, "worktree", "add", "-q", "-b", "wt", str(checkout))
        with self.assertRaisesRegex(hwt.WorkflowError, "linked worktree"):
            self.add(checkout)
        with self.assertRaisesRegex(hwt.WorkflowError, "already configured"):
            self.add(self.repo, repositories={"other": {"path": str(self.repo)}})

    def test_refuses_a_repository_outside_the_approved_root(self):
        outside = self.root / "elsewhere"
        hwt.git(self.root, "init", "-q", str(outside))
        with self.assertRaises(hwt.SafetyError):
            self.add(outside)


class FrontendSelectionTests(unittest.TestCase):
    CLEAN = {k: v for k, v in os.environ.items()
             if k not in ("HERDR_ENV", "HERDR_PLUGIN_EVENT", "HERDR_WORKSPACE_ID", "HC_TERMINAL_ID")}

    def run_main(self, config_text, *argv, env=None):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            (Path(tmp) / "r").mkdir()
            tmp = Path(tmp).as_posix()  # TOML strings: no backslashes
            config.write_text(f'canonical_root = "{tmp}/r"\nworktree_root = "{tmp}"\nrepositories = {{}}\n'
                              + config_text)
            with mock.patch.object(hwt, "cmd_list") as cmd_list, \
                 mock.patch.dict(os.environ, {**self.CLEAN, "HWT_STATE_DIR": tmp, **(env or {})}, clear=True):
                self.assertEqual(hwt.main(["--config", str(config), *argv, "list"]), 0)
            return cmd_list.call_args.args[3]

    def test_config_chooses_desktop_and_the_flag_overrides_it(self):
        self.assertIsInstance(self.run_main('frontend = "desktop"\n'), hwt.HerdrCore)
        self.assertIsInstance(self.run_main(""), hwt.Herdr)
        self.assertIsInstance(self.run_main('frontend = "desktop"\n', "--frontend", "tui"), hwt.Herdr)

    def test_the_herdr_it_runs_in_wins_over_config(self):
        # An agent in a Desktop terminal, with the config still on tui.
        self.assertIsInstance(self.run_main("", env={"HC_TERMINAL_ID": "t3"}), hwt.HerdrCore)
        # A TUI pane, or the TUI plugin's own hooks, with the config on desktop.
        self.assertIsInstance(self.run_main('frontend = "desktop"\n', env={"HERDR_ENV": "1"}), hwt.Herdr)
        self.assertIsInstance(self.run_main('frontend = "desktop"\n', env={"HERDR_PLUGIN_EVENT": "worktree.created"}), hwt.Herdr)
        # The TUI started inside a Desktop terminal: its panes are still the TUI's.
        self.assertIsInstance(self.run_main("", env={"HC_TERMINAL_ID": "t3", "HERDR_ENV": "1"}), hwt.Herdr)


@unittest.skipUnless(os.name == "posix", "installer run needs POSIX")
class DesktopInstallTests(unittest.TestCase):
    def test_desktop_install_needs_no_herdr_and_writes_the_desktop_frontend(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "repos" / "demo").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(home / "repos" / "demo")], check=True)
            env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}  # no herdr on PATH
            result = subprocess.run(
                [sys.executable, str(Path(hwt.__file__).with_name("install.py")),
                 "--desktop", "--repos-root", str(home / "repos")],
                env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = tomllib.loads((home / ".config/herdr-corral/config.toml").read_text())
            self.assertEqual(config["frontend"], "desktop")
            self.assertIn("demo", config["repositories"])
            self.assertTrue((home / ".local/bin/hwt").exists())


@unittest.skipUnless(os.name == "nt", "the Windows installer run")
class WindowsDesktopInstallTests(unittest.TestCase):
    def test_desktop_install_writes_hwt_cmd_that_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "repos" / "demo").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(home / "repos" / "demo")], check=True)
            bin_dir = home / ".local" / "bin"
            # bin already on PATH, so the run leaves the user's registry PATH alone.
            env = {**os.environ, "USERPROFILE": str(home), "HOME": str(home),
                   "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
            result = subprocess.run(
                [sys.executable, str(Path(hwt.__file__).with_name("install.py")),
                 "--desktop", "--repos-root", str(home / "repos")],
                env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = tomllib.loads((home / ".config/herdr-corral/config.toml").read_text(encoding="utf-8"))
            self.assertEqual(config["frontend"], "desktop")
            self.assertEqual(Path(config["repositories"]["demo"]["path"]), (home / "repos" / "demo").resolve())
            launcher = bin_dir / "hwt.cmd"
            self.assertTrue(launcher.exists())
            info = subprocess.run([str(launcher), "--frontend", "desktop", "info", str(home / "repos" / "demo")],
                                  env=env, text=True, capture_output=True, encoding="utf-8")
            self.assertEqual(info.returncode, 0, info.stderr)
            self.assertEqual(json.loads(info.stdout)["repository"], "demo")


if __name__ == "__main__":
    unittest.main()
