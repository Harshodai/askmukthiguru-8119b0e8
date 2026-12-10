"""Spec 15 SLO "provider failure rate": an alert must exist, be wired to real
metrics, and have a runbook anchor.

Why: guru_llm_errors_total was exported but no rule watched it, so a provider
outage or rate-limit storm could not page anyone.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ALERT = "LLMProviderErrorRateHigh"


def _rule() -> dict:
    cfg = yaml.safe_load((ROOT / "infrastructure/prometheus/alerting-rules.yml").read_text())
    rules = {r["alert"]: r for g in cfg["groups"] for r in g["rules"] if "alert" in r}
    assert ALERT in rules, f"{ALERT} missing from alerting-rules.yml"
    return rules[ALERT]


def test_alert_uses_exported_metrics_with_zero_traffic_guard():
    expr = re.sub(r"\s+", " ", _rule()["expr"])
    assert "guru_llm_errors_total" in expr
    # Failed calls may not observe latency, so the denominator adds errors back.
    assert "guru_llm_latency_seconds_count" in expr
    assert "1e-9" in expr  # no divide-by-zero on an idle system


def test_alert_metrics_exist_in_registry():
    src = (ROOT / "backend/app/metrics.py").read_text()
    assert '"guru_llm_errors_total"' in src and '"guru_llm_latency_seconds"' in src


def test_alert_has_runbook_anchor():
    rb = _rule()["annotations"]["runbook"]
    path, anchor = rb.split("#")
    assert f'<a name="{anchor}">' in (ROOT / path).read_text()
