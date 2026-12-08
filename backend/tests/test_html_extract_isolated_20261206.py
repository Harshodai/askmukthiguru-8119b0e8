"""OPEN-ENG-04: untrusted HTML is parsed in a resource-limited child, parent re-verifies.

Real child processes throughout; the failure cases swap the child's argv for a hostile
program (sleep / memory hog / garbage / huge output) while keeping the REAL parent timeout,
rlimit preexec and result validation, so what is under test is the containment, not bs4.
"""

import hashlib
import subprocess
import sys

import pytest

from ingestion import html_extract_isolated as iso
from ingestion.html_extract_isolated import HTMLParseIsolationError, parse_html_isolated

_real_run = subprocess.run


def _hostile(monkeypatch, program: str) -> None:
    def run(argv, **kw):
        return _real_run([sys.executable, "-c", program], **kw)

    monkeypatch.setattr(iso.subprocess, "run", run)


def test_extracts_and_parent_recomputes_hashes():
    html = "<html><head><title> T </title><script>var x</script></head><body><nav>menu</nav><main><p>Hello</p></main></body></html>"
    r = parse_html_isolated(html)
    assert (r.title, r.text) == ("T", "Hello")
    assert r.source_sha256 == hashlib.sha256(html.encode()).hexdigest()
    assert r.text_sha256 == hashlib.sha256(b"Hello").hexdigest()


def test_malformed_markup_does_not_crash_parent():
    r = parse_html_isolated(b"<<<\xff\xfe<div><p>unclosed <b>x</i></p")
    assert isinstance(r.text, str)


def test_oversize_input_refused_before_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("child must not be spawned")

    monkeypatch.setattr(iso.subprocess, "run", boom)
    with pytest.raises(HTMLParseIsolationError, match="size limit"):
        parse_html_isolated(b"x" * (iso.MAX_HTML_BYTES + 1))


def test_wall_clock_timeout_kills_child(monkeypatch):
    _hostile(monkeypatch, "import time; time.sleep(60)")
    with pytest.raises(HTMLParseIsolationError, match="timed out"):
        parse_html_isolated("<p>x</p>", timeout_s=1)


@pytest.mark.skipif(sys.platform != "linux", reason="macOS refuses RLIMIT_AS")
def test_address_space_limit_stops_memory_hog(monkeypatch):
    _hostile(monkeypatch, "b = bytearray(3 << 30); print('{}')")
    with pytest.raises(HTMLParseIsolationError):
        parse_html_isolated("<p>x</p>", timeout_s=10)


def test_garbage_child_output_is_refused(monkeypatch):
    _hostile(monkeypatch, "print('not json')")
    with pytest.raises(HTMLParseIsolationError, match="resource limits"):
        parse_html_isolated("<p>x</p>")


def test_child_cannot_return_oversized_text(monkeypatch):
    _hostile(
        monkeypatch,
        f"import json; print(json.dumps({{'title': '', 'text': 'a' * {iso.MAX_TEXT_CHARS + 1}}}))",
    )
    with pytest.raises(HTMLParseIsolationError, match="oversized"):
        parse_html_isolated("<p>x</p>")


def test_child_error_class_only_crosses_boundary(monkeypatch):
    _hostile(monkeypatch, 'import sys; print(\'{"error": "RecursionError"}\'); sys.exit(3)')
    with pytest.raises(HTMLParseIsolationError, match="RecursionError"):
        parse_html_isolated("<p>x</p>")


def test_pipeline_extract_clean_text_is_isolated_and_fails_closed(monkeypatch):
    from ingestion import web_ingest_pipeline as w

    assert w.extract_clean_text("<main>ok</main>") == ("", "ok")
    _hostile(monkeypatch, "import time; time.sleep(60)")
    # default arg was bound at def time, so patch the call path explicitly
    monkeypatch.setattr(w, "parse_html_isolated", lambda h: iso.parse_html_isolated(h, timeout_s=1))
    with pytest.raises(HTMLParseIsolationError):
        w.extract_clean_text("<main>ok</main>")
