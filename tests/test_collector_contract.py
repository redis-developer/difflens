import unittest

import collector


class ReportContractTests(unittest.TestCase):
    def test_local_and_downloaded_json_have_one_strict_decoder(self):
        self.assertEqual(collector.parse_json(b'{"name": "ok"}'), {"name": "ok"})
        for raw in (b'{"x":1,"x":2}', b'{"x": NaN}', b"[Infinity]", b"[-1e309]", b'"\xff"'):
            with self.subTest(data=raw), self.assertRaises(ValueError):
                collector.parse_json(raw)

    def test_one_transition_per_entity_and_identity(self):
        changes = [
            {
                "entity": "dependency",
                "identity": "click",
                "action": "add",
                "before": None,
                "after": "9",
            },
            {
                "entity": "dependency",
                "identity": "click",
                "action": "remove",
                "before": "8",
                "after": None,
            },
        ]
        row = {"name": "deps", "result": "needs_review", "diff": changes}
        with self.assertRaisesRegex(ValueError, "duplicate"):
            collector.validate_report({"checks": [row]}, {"deps": "checks/deps"})
