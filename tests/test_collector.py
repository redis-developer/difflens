import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from collector import validate_report

TOOL = Path(__file__).resolve().parents[1] / "collector.py"


class CollectorTests(unittest.TestCase):
    def test_publisher_requires_exactly_one_row_per_registered_command(self):
        registry = {"deps": "guards/deps", "api": "guards/api"}
        deps = {"name": "deps", "result": "pass", "diff": []}
        api = {"name": "api", "result": "pass", "diff": []}
        self.assertEqual(
            validate_report({"checks": [deps, api]}, registry), {"checks": [api, deps]}
        )
        for checks in ([deps], [deps, deps], [api, deps, {**api, "name": "extra"}]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                validate_report({"checks": checks}, registry)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "base"
        self.candidate = self.root / "candidate"
        self.output = self.root / "out"
        (self.base / ".github").mkdir(parents=True)
        (self.base / "guards").mkdir()
        self.candidate.mkdir()
        self.registry = self.base / ".github/guardrails.json"
        self.registry.write_text('{"deps":"guards/deps"}')

    def adapter(self, body):
        path = self.base / "guards/deps"
        path.write_text("#!" + sys.executable + "\n" + body)
        path.chmod(0o755)

    def run_collector(self):
        return subprocess.run(
            [sys.executable, TOOL, self.base, self.candidate, self.output],
            capture_output=True,
            text=True,
        )

    def test_missing_output_after_a_clean_run_blocks_and_withdraws_old_report(self):
        self.adapter(
            "import sys\nfrom pathlib import Path\n"
            """Path(sys.argv[3]).write_text('{"name":"deps","result":"pass","diff":[]}')"""
        )
        self.assertEqual(self.run_collector().returncode, 0)
        self.assertEqual(
            json.loads((self.output / "report.json").read_text())["checks"],
            [{"name": "deps", "result": "pass", "diff": []}],
        )
        self.adapter("pass")
        failed = self.run_collector()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("DiffLens collection failed", failed.stderr)
        self.assertFalse((self.output / "report.json").exists())

    def test_invalid_result_cannot_be_published(self):
        for raw in (
            '{"name":"deps","result":"needs_review","diff":[]}',
            '{"name":"deps","result":"pass","diff":[{}]}',
            '{"name":"other","result":"pass","diff":[]}',
            '{"name":"deps","result":"error","diff":[]}',
            '{"name":"deps","result":"error","result":"pass","diff":[]}',
            '{"name":"deps","result":"pass","diff":[],"ignored":1}',
            '{"name":"deps","result":"needs_review","diff":[{"entity":"pin","identity":"click","action":"modify","before":"8","after":"8"}]}',
        ):
            with self.subTest(raw=raw):
                self.adapter(
                    "from pathlib import Path\nimport sys\nPath(sys.argv[3]).write_text("
                    + repr(raw)
                    + ")"
                )
                self.assertNotEqual(self.run_collector().returncode, 0)
                self.assertFalse((self.output / "report.json").exists())

    def test_change_uses_target_adapter_and_fixed_input_directories(self):
        self.adapter(
            "import json, sys\nfrom pathlib import Path\n"
            "base, candidate, output = map(Path, sys.argv[1:])\n"
            "change = dict(entity='pin',identity='click',action='modify',"
            "before=(base/'pin').read_text(),after=(candidate/'pin').read_text())\n"
            "output.write_text(json.dumps(dict(name='deps',result='needs_review',diff=[change])))"
        )
        (self.base / "pin").write_text("8")
        (self.candidate / "pin").write_text("9")
        (self.candidate / "guards").mkdir()
        (self.candidate / "guards/deps").write_text("should not execute")
        result = self.run_collector()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads((self.output / "report.json").read_text()),
            {
                "checks": [
                    {
                        "name": "deps",
                        "result": "needs_review",
                        "diff": [
                            {
                                "entity": "pin",
                                "identity": "click",
                                "action": "modify",
                                "before": "8",
                                "after": "9",
                            }
                        ],
                    }
                ]
            },
        )

    def test_registry_cannot_run_a_command_outside_the_target(self):
        self.adapter(
            "import sys\nfrom pathlib import Path\n"
            """Path(sys.argv[3]).write_text('{"name":"deps","result":"pass","diff":[]}')"""
        )
        (self.base / "guards/deps").rename(self.root / "external")
        (self.base / "guards/link").symlink_to(self.root / "external")
        for path in ("../external", "guards/link", str(self.root / "external")):
            with self.subTest(path=path):
                self.registry.write_text(json.dumps({"deps": path}))
                self.assertNotEqual(self.run_collector().returncode, 0)
