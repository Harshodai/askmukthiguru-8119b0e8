"""PV3: every telemetry column / span attribute / safety-log field in code is inventoried."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
INVENTORY = json.loads(
    (BACKEND.parent / "docs" / "operations" / "telemetry-field-inventory.json").read_text()
)
PII_CLASSES = {"none", "pseudonymous_id", "user_content"}


def _payload_keys(path: Path) -> set[str]:
    """String keys of dict literals that become telemetry rows.

    Why AST: a dict assigned to ``*payload`` or appended to ``*payloads`` is what the
    sink inserts, so a new column added there is caught without a hand-kept list.
    """
    keys: set[str] = set()

    def add(node: ast.AST) -> None:
        if isinstance(node, ast.Dict):
            keys.update(k.value for k in node.keys if isinstance(k, ast.Constant))

    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if any(n.endswith("payload") for n in names):
                add(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id.endswith("payloads")
        ):
            for arg in node.args:
                add(arg)
    return keys


def test_inventory_shape() -> None:
    assert INVENTORY["schema_version"] == "telemetry-field-inventory-v1"
    for table in INVENTORY["tables"]:
        assert table["retention_plane"] in INVENTORY["retention_reference"]
        assert len({c["name"] for c in table["columns"]}) == len(table["columns"])
        for col in table["columns"]:
            assert col["purpose"] and col["redaction"] and col["pii_class"] in PII_CLASSES


def test_every_emitted_column_is_inventoried() -> None:
    listed = {c["name"] for t in INVENTORY["tables"] for c in t["columns"]}
    emitted = _payload_keys(BACKEND / "app" / "telemetry_sink.py") | _payload_keys(
        BACKEND / "app" / "telemetry_db.py"
    )
    assert emitted, "AST scan found no payloads; the scanner is broken"
    assert emitted - listed == set()


def test_every_span_attribute_is_inventoried() -> None:
    static = set(INVENTORY["span_attributes"]["static"])
    prefixes = tuple(INVENTORY["span_attributes"]["dynamic_prefixes"])
    found: set[str] = set()
    fprefix: set[str] = set()
    for name in ("tracing.py", "llm_tracing.py", "workflow_telemetry.py"):
        text = (BACKEND / "app" / name).read_text()
        found |= set(re.findall(r'set_attribute\(\s*"([^"]+)"', text))
        fprefix |= {p + "." for p in re.findall(r'set_attribute\(\s*f"(\w+)\.\{', text)}
    assert found, "regex found no span attributes; the scanner is broken"
    assert found - static == set()
    assert fprefix <= set(prefixes)


def test_safety_log_fields_are_inventoried() -> None:
    text = (BACKEND / "services" / "safety_telemetry.py").read_text()
    fields = set(re.findall(r"(\w+)=%s", text))
    assert fields - set(INVENTORY["log_events"]["SAFETY_EVENT"]["fields"]) == set()
