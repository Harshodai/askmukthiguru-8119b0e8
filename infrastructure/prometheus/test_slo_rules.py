"""Static checks for the documented SLO alert contract; not a PromQL evaluator."""

import re
import unittest
from pathlib import Path

import yaml


class LatencyAlertRulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = yaml.safe_load((Path(__file__).parent / "alerting-rules.yml").read_text())
        cls.rules = {
            rule["alert"]: rule
            for group in config["groups"]
            for rule in group["rules"]
            if "alert" in rule
        }

    def test_latency_alerts_use_both_windows_and_preserve_tier(self):
        for name, windows, threshold, duration, severity in (
            ("ChatLatencySLOPage", ("1h", "5m"), "0.05", "2m", "page"),
            ("ChatLatencySLOHigh", ("6h", "30m"), "0.01", "30m", "warn"),
        ):
            with self.subTest(alert=name):
                rule = self.rules[name]
                expression = re.sub(r"\s+", " ", rule["expr"]).strip()
                clauses = re.split(r"\s+and\s+", expression)
                self.assertEqual(len(clauses), 2)
                for clause, window in zip(clauses, windows):
                    numerator = f"sum by (tier) (rate(slo_latency_violations_total[{window}]))"
                    denominator = f"sum by (tier) (rate(slo_latency_seconds_count[{window}]))"
                    self.assertEqual(
                        clause,
                        f"( {numerator} / ({denominator} + 1e-9) > {threshold} )",
                    )
                self.assertNotIn("slo_latency_seconds_bucket", expression)
                self.assertEqual(rule["for"], duration)
                self.assertEqual(rule["labels"]["severity"], severity)


if __name__ == "__main__":
    unittest.main()
