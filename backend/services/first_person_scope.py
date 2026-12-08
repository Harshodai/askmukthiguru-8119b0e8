"""Canonical source/tenant/corpus scope for first-person spans (ADR G8, OPEN-ENG-29).

Why this exists: a first-person span used to carry no tenant, corpus or source
identity, so the only isolation was "the collection is frozen to the default
tenant" (M4). The canonical evidence registry scopes every read by
``(tenant_id, corpus_id)`` and names every source by ``source_id``; this module
gives a first-person span the same three coordinates and ONE rule for them:

* A span that carries ``tenant_id``/``corpus_id`` is only ever served inside
  exactly that scope. Mismatch is a refusal, never a widening.
* A span that carries neither is mapped to the default tenant/corpus ONLY on a
  frozen legacy P&K collection, where the freeze (``_assert_collection_scope``)
  already guarantees nothing else was ever written. That mapping is explicit and
  reported (``from_frozen_default``), it is not a silent default.
* On any other collection a span without a complete scope is refused (I1: a
  missing scope raises, it never defaults).

No LLM, no inference from text: scope is read from the payload (or, for a
canonical span, copied from the verified active registry row), nothing else.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.config import settings
from domain.evidence_contract import make_source_id


class FirstPersonScopeError(ValueError):
    """A first-person span has no usable canonical scope; callers must refuse it."""


@dataclass(frozen=True)
class SpanScope:
    tenant_id: str
    corpus_id: str
    # None only for a legacy span whose source URL is not a bare YouTube watch URL;
    # never guessed. Canonical (non-frozen) spans always carry it.
    source_id: str | None
    from_frozen_default: bool


def default_scope() -> tuple[str, str]:
    """The tenant/corpus the frozen legacy P&K collections belong to."""
    return (
        (settings.default_tenant_id or "oneness").strip().lower(),
        (settings.default_corpus_id or "askmukthiguru").strip(),
    )


def _clean(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _bare_watch_source_id(source_url: Any) -> str | None:
    """``make_source_id`` of a bare ``https://www.youtube.com/watch?v=<id>`` URL, else None.

    The registry names a video source by its bare watch URL; a URL with a ``&t=``
    playback time is a citation URL, not the registered identity, so deriving an ID
    from it would produce an ID no registry row has. Not a bare watch URL -> None.
    """
    url = _clean(source_url)
    if not url:
        return None
    try:
        parts = urlsplit(url)
        query = parse_qs(parts.query)
    except ValueError:
        return None
    if (
        parts.scheme == "https"
        and parts.hostname in {"youtube.com", "www.youtube.com"}
        and parts.path == "/watch"
        and list(query) == ["v"]
        and len(query["v"]) == 1
    ):
        return make_source_id(url)
    return None


def span_scope(payload: Mapping[str, Any], *, frozen_legacy: bool) -> SpanScope:
    """Resolve a span payload's canonical scope or raise ``FirstPersonScopeError``."""
    tenant = _clean(payload.get("tenant_id"))
    corpus = _clean(payload.get("corpus_id"))
    source_id = _clean(payload.get("source_id"))
    derived = _bare_watch_source_id(payload.get("source_url"))
    if source_id and derived and source_id != derived:
        # A payload naming one source while its URL names another is corrupt.
        raise FirstPersonScopeError("span source_id does not match its source URL")
    source_id = source_id or derived

    if tenant is None and corpus is None:
        if not frozen_legacy:
            raise FirstPersonScopeError("span carries no tenant or corpus scope")
        d_tenant, d_corpus = default_scope()
        return SpanScope(d_tenant, d_corpus, source_id, from_frozen_default=True)
    if tenant is None or corpus is None:
        # Half a scope is never completed from defaults.
        raise FirstPersonScopeError("span carries an incomplete tenant/corpus scope")
    if not frozen_legacy and source_id is None:
        raise FirstPersonScopeError("canonical span carries no source_id")
    return SpanScope(tenant.lower(), corpus, source_id, from_frozen_default=False)


def span_in_scope(
    payload: Mapping[str, Any], *, tenant_id: str, corpus_id: str, frozen_legacy: bool
) -> bool:
    """True only when the span's resolved scope equals the requested scope exactly."""
    clean_tenant = tenant_id.strip().lower() if isinstance(tenant_id, str) else ""
    clean_corpus = corpus_id.strip() if isinstance(corpus_id, str) else ""
    if not clean_tenant or not clean_corpus:
        return False
    try:
        scope = span_scope(payload, frozen_legacy=frozen_legacy)
    except FirstPersonScopeError:
        return False
    return scope.tenant_id == clean_tenant and scope.corpus_id == clean_corpus


def canonical_citation_in_scope(citation: Any, *, tenant_id: str, corpus_id: str) -> bool:
    """True only when ``citation`` carries complete canonical identity matching ``(tenant_id, corpus_id)``."""
    clean_tenant = tenant_id.strip().lower() if isinstance(tenant_id, str) else ""
    clean_corpus = corpus_id.strip() if isinstance(corpus_id, str) else ""
    if not clean_tenant or not clean_corpus or not isinstance(citation, Mapping):
        return False
    if any(
        not isinstance(citation.get(k), str) or not citation[k].strip()
        for k in ("evidence_id", "source_id", "tenant_id", "corpus_id")
    ):
        return False
    return (
        citation["tenant_id"].strip().lower() == clean_tenant
        and citation["corpus_id"].strip() == clean_corpus
    )


if __name__ == "__main__":
    legacy = {"source_url": "https://www.youtube.com/watch?v=abcdefghijk"}
    assert span_scope(legacy, frozen_legacy=True).from_frozen_default
    assert span_scope(legacy, frozen_legacy=True).source_id
    try:
        span_scope(legacy, frozen_legacy=False)
    except FirstPersonScopeError:
        pass
    else:
        raise AssertionError("unscoped span on a non-frozen collection must be refused")
    print("first_person_scope self-check ok")
