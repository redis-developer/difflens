import json
import subprocess
import tempfile
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "examples/dependencies/run"


class DependencyExampleTests(unittest.TestCase):
    def check(self, before, after):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        base, merged, output = root / "base", root / "merged", root / "result.json"
        for folder, text in ((base, before), (merged, after)):
            folder.mkdir()
            (folder / "requirements.txt").write_text(text)
        return subprocess.run([CHECK, base, merged, output], capture_output=True, text=True), output

    def test_exact_pins_report_each_change(self):
        run, output = self.check("requests==2.31.0\nflask==3.0.0", "requests==2.32.0\nrich==13.7.0")
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(output.read_text())
        self.assertEqual(report["result"], "needs_review")
        self.assertEqual(
            [(d["identity"], d["action"], d["before"], d["after"]) for d in report["diff"]],
            [
                ("flask", "remove", "3.0.0", None),
                ("requests", "modify", "2.31.0", "2.32.0"),
                ("rich", "add", None, "13.7.0"),
            ],
        )

    def test_unchanged_pins_pass(self):
        run, output = self.check("My_Pkg==1.0\nb==2.0", "# comment\nb==2.0\n\nmy-pkg==1.0\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(output.read_text())
        self.assertEqual(report, {"name": "dependencies", "result": "pass", "diff": []})

    def test_duplicate_packages_and_unsupported_requirements_fail_on_either_side(self):
        valid = "requests==2.32.0"
        for invalid in (
            "requests==2.31.0\nrequests==2.32.0",
            "My_Pkg==1.0\nmy-pkg==1.0",
            'requests==2.31.0 ; python_version < "3.11"\n'
            'requests==2.32.0 ; python_version >= "3.11"',
            'requests==2.32.0 ; python_version >= "3.11"',
            "requests>=2.0",
            "requests==2.*",
            "requests[extra]==2.0",
            "requests==2.0 # inline",
            "requests==",
            "-r other.txt",
        ):
            for before, after in ((invalid, valid), (valid, invalid)):
                with self.subTest(before=before, after=after):
                    run, output = self.check(before, after)
                    self.assertNotEqual(run.returncode, 0)
                    self.assertFalse(output.exists())
