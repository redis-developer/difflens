"""Invoke real adapters with real CLI arguments on throwaway source trees."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import collector


class AdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.base, self.candidate, self.output = root / "base", root / "candidate", root / "out"
        for tree in (self.base, self.candidate):
            (tree / ".github").mkdir(parents=True)
            (tree / "guardrails").mkdir()
            (tree / "pin").write_text("1" if tree == self.base else "2")
            self.registry(tree, {"first": "guardrails/first"})

    def registry(self, tree, commands):
        (tree / ".github/guardrails.json").write_text(json.dumps(commands))

    def adapter(self, tree, name="first", body="", output=None):
        path = tree / "guardrails" / name
        path.parent.mkdir(exist_ok=True)
        if output is None:
            output = json.dumps(dict(name=name.split("/")[0], result="pass", diff=[]))
        path.write_text(
            f"#!{sys.executable}\nimport sys,os\nfrom pathlib import Path\n"
            f"b,c,out=map(Path,sys.argv[1:])\n{body}\nout.write_text({output!r})\n"
        )
        path.chmod(0o755)
        return path

    def cli(self, *args, env=None):
        return subprocess.run(
            [sys.executable, collector.__file__, self.base, self.candidate, self.output, *args],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_each_command_reads_fresh_sources_and_private_working_files(self):
        self.registry(self.base, {"first": "guardrails/first", "second": "guardrails/second"})
        self.adapter(
            self.base,
            body="""
(b / 'pin').write_text('changed')
(c / 'pin').write_text('changed')
Path('build-file').write_text('changed')
""",
        )
        self.adapter(
            self.base,
            "second",
            body="""
assert (b / 'pin').read_text() == '1'
assert (c / 'pin').read_text() == '2'
assert not Path('build-file').exists()
assert 'GH_TOKEN' not in os.environ and 'GITHUB_OUTPUT' not in os.environ
assert Path(os.environ['HOME']).is_dir()
""",
        )
        r = self.cli(env=dict(os.environ, GH_TOKEN="fixture", GITHUB_OUTPUT="ignored"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.base / "pin").read_text(), "1")
        self.assertEqual((self.candidate / "pin").read_text(), "2")

    def test_failed_and_timed_out_commands_cleanup_without_report(self):
        for source in ("(b/'pin').unlink(); sys.exit(7)", "import time; time.sleep(2)"):
            with self.subTest(source=source):
                self.adapter(self.base, body=source)
                with (
                    patch.object(collector, "TIMEOUT_SECONDS", 0.25),
                    self.assertRaises(subprocess.SubprocessError),
                ):
                    collector.collect(self.base, self.candidate, self.output)
                self.assertFalse((self.output / "report.json").exists())
                self.assertEqual((self.base / "pin").read_text(), "1")

    def test_installation_uses_real_executable_and_runtime(self):
        self.adapter(self.base)
        install = self.adapter(self.candidate)
        for script, mode in ((install.read_text(), 0o644), ("#!/not/installed\n", 0o755)):
            with self.subTest(mode=mode):
                install.write_text(script)
                install.chmod(mode)
                if mode == 0o644:
                    with self.assertRaisesRegex(ValueError, "executable"):
                        collector.load_registry(self.candidate)
                self.assertEqual(self.cli().returncode, 0)
                self.assertNotEqual(self.cli("--preflight").returncode, 0)
        self.adapter(self.candidate)
        result = self.cli("--preflight")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_preflight_requires_valid_results_and_installed_self_tests(self):
        self.registry(self.candidate, {"first": "guardrails/first/run"})
        self.adapter(self.candidate, "first/run", output="invalid JSON")
        self.assertNotEqual(self.cli("--preflight").returncode, 0)
        self.adapter(self.candidate, "first/run")
        self.assertEqual(self.cli("--preflight").returncode, 0)
        self.assertFalse((self.output / "report.json").exists())
        test = self.candidate / "guardrails/first/test"
        test.write_text("#!/bin/sh\nexit 1\n")
        test.chmod(0o755)
        self.assertNotEqual(self.cli("--preflight").returncode, 0)

    def test_preflight_ignores_matching_application_tests(self):
        for tree in (self.base, self.candidate):
            self.registry(tree, {"first": "guardrails/first/run"})
            test = self.adapter(tree, "first/run").with_name("test")
            test.write_text("#!/bin/sh\necho 'guardrail test ran'\n")
            test.chmod(0o755)
            (tree / "tests").mkdir()
            (tree / "tests/test_first.py").write_text(
                "print('application test ran')\nraise SystemExit(7)\n"
            )
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("guardrail test ran", result.stdout)
        result = self.cli("--preflight")
        self.assertIn("guardrail test ran", result.stdout)
        self.assertNotIn("application test ran", result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_preflight_checks_capture_compatibility_of_the_interpreter(self):
        proposed = self.adapter(self.candidate)
        # env -S might run locally but the collector cannot identify this interpreter.
        proposed.write_text(proposed.read_text().replace(sys.executable, "/usr/bin/env -S python3"))
        result = self.cli("--preflight")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("runtime", result.stderr)

    def test_checkout_links_cannot_redirect_writes_back_to_original_input(self):
        source = self.base / "pin"
        (self.candidate / "leak").symlink_to(source)
        self.adapter(self.base, body="(c/'leak').write_text('changed')")
        result = self.cli()
        self.assertEqual(source.read_text(), "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.output / "report.json").exists())

    def test_internal_relative_links_continue_to_resolve_within_the_copy(self):
        (self.candidate / "link").symlink_to("pin")
        self.adapter(self.base, body="(c/'link').write_text('workspace')")
        result = self.cli()
        self.assertEqual((self.candidate / "pin").read_text(), "2")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_preflight_rejects_path_aliases_missing_from_git_tree(self):
        self.adapter(self.candidate, "first/run")
        self.registry(self.candidate, {"first": "./guardrails/first/run"})
        self.assertNotEqual(self.cli("--preflight").returncode, 0)
