#!/usr/bin/env python3
"""Closed-loop /api/chat load generator for the disposable observability-load stack.

Runs INSIDE the stack's internal network (API_URL is a compose service name). Refuses any
host that is not a bare compose service name or loopback, so it cannot be aimed at a hosted
or production URL. Each request mints a fresh signed anonymous session (same JWT_SECRET as
the API) so the per-session anonymous quota never masks latency; every question carries a
unique tail so the exact cache never answers it.

  --workers N --ramp-s R   workers start evenly over R seconds, then hold until --duration
  --think-s T              mean pause between a worker's requests (0 = saturating)

Output: one JSON document (overall + per-minute percentiles, status mix, served/abstain mix).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from urllib.parse import urlparse

import httpx

sys.path.insert(0, "/workspace/backend")
from services.auth_service import issue_anon_session_token  # noqa: E402

# In-corpus (served a clip) and out-of-corpus (abstain) mix; both run the real first-person path.
IN_CORPUS = [
    "how do I notice the space between two breaths in daily meditation",
    "what helps stillness when my attention wanders during meditation",
    "how do I let thoughts pass without following them",
    "how can I return to a quiet moment in my day",
]
OUT_OF_CORPUS = [
    "what is the capital of France",
    "how do I configure a kubernetes ingress controller",
    "who won the cricket world cup in 2011",
]
IN_CORPUS_SHARE = 0.7


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 3)


def summarize(lat: list[float]) -> dict:
    return {
        "n": len(lat),
        "p50": pct(lat, 50),
        "p95": pct(lat, 95),
        "p99": pct(lat, 99),
        "max": pct(lat, 100),
        "mean": round(statistics.fmean(lat), 3) if lat else None,
    }


async def worker(
    c: httpx.AsyncClient, a: argparse.Namespace, start_at: float, stop_at: float, rows: list
) -> None:
    await asyncio.sleep(max(0.0, start_at - time.monotonic()))
    while time.monotonic() < stop_at:
        inc = random.random() < IN_CORPUS_SHARE
        q = random.choice(IN_CORPUS if inc else OUT_OF_CORPUS) + f" (ref {uuid.uuid4().hex[:8]})"
        body = {
            "messages": [],
            "user_message": q,
            "session_id": issue_anon_session_token()["token"],
            "language": "en",
        }
        t0 = time.monotonic()
        status, served, err = 0, None, None
        try:
            r = await c.post("/api/chat", json=body)
            status = r.status_code
            if a.honor_retry_after and status in (429, 503):
                # Frontend-like client: back off as told (capped) instead of hammering a shed server.
                await asyncio.sleep(min(30.0, float(r.headers.get("retry-after", 3))))
            if status == 200:
                served = bool(r.json().get("citations"))
        except httpx.HTTPError as exc:
            err = type(exc).__name__
        t1 = time.monotonic()
        rows.append((t0, t1 - t0, status, served, inc, err))
        if a.think_s > 0:
            await asyncio.sleep(a.think_s * random.uniform(0.5, 1.5))


async def run(a: argparse.Namespace) -> dict:
    rows: list[tuple] = []
    limits = httpx.Limits(max_connections=a.workers + 10, max_keepalive_connections=a.workers + 10)
    async with httpx.AsyncClient(base_url=a.api_url, timeout=a.timeout_s, limits=limits) as c:
        # warm-up outside the measured window (ONNX session, connection pools)
        warm: list = []
        await asyncio.gather(
            *(
                worker(
                    c,
                    argparse.Namespace(think_s=0, honor_retry_after=False),
                    time.monotonic(),
                    time.monotonic() + 0.01,
                    warm,
                )
                for _ in range(4)
            )
        )
        t0 = time.monotonic()
        stop_at = t0 + a.duration
        tasks = [
            worker(c, a, t0 + (i * a.ramp_s / max(1, a.workers)), stop_at, rows)
            for i in range(a.workers)
        ]
        await asyncio.gather(*tasks)
        wall = time.monotonic() - t0
    ok = [r for r in rows if r[2] == 200]
    lat_all = [r[1] for r in ok]
    per_min: dict[int, list[float]] = defaultdict(list)
    for t, lat, _st, *_ in ok:
        per_min[int((t - t0) // 60)].append(lat)
    status_mix = Counter(str(r[2]) if r[2] else f"conn:{r[5]}" for r in rows)
    bad = [r for r in rows if r[2] != 200]
    return {
        "workers": a.workers,
        "ramp_s": a.ramp_s,
        "think_s": a.think_s,
        "honor_retry_after": a.honor_retry_after,
        "duration_s": a.duration,
        "wall_s": round(wall, 1),
        "requests": len(rows),
        "throughput_rps": round(len(rows) / wall, 2),
        "status_mix": dict(status_mix),
        "error_rate": round(len(bad) / len(rows), 5) if rows else None,
        "served_clip": sum(1 for r in ok if r[3]),
        "abstained": sum(1 for r in ok if r[3] is False),
        "latency_s_all_200": summarize(lat_all),
        "latency_s_in_corpus": summarize([r[1] for r in ok if r[4]]),
        "latency_s_out_of_corpus": summarize([r[1] for r in ok if not r[4]]),
        "per_minute": {str(m): summarize(v) for m, v in sorted(per_min.items())},
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--api-url", required=True)
    ap.add_argument("--workers", type=int, required=True)
    ap.add_argument("--duration", type=float, required=True)
    ap.add_argument("--ramp-s", type=float, default=0.0)
    ap.add_argument("--think-s", type=float, default=0.0)
    ap.add_argument(
        "--honor-retry-after",
        action="store_true",
        help="sleep Retry-After on 429/503 (as the frontend does)",
    )
    ap.add_argument("--timeout-s", type=float, default=60.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    host = urlparse(a.api_url).hostname or ""
    if "." in host and host not in {"127.0.0.1", "localhost"}:
        sys.exit(
            f"refusing non-local host {host!r}: this generator only targets the disposable stack"
        )
    rep = asyncio.run(run(a))
    with open(a.out, "w") as fh:
        json.dump(rep, fh, indent=2)
    print(json.dumps({k: v for k, v in rep.items() if k != "per_minute"}, indent=2))


if __name__ == "__main__":
    main()
