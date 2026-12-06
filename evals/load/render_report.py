#!/usr/bin/env python3
"""Print markdown tables (latency, errors, container CPU/memory over time) from a run dir."""

from __future__ import annotations

import csv
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

d = Path(sys.argv[1])


def mem_mib(s: str) -> float:
    m = re.match(r"([\d.]+)\s*([KMG]i?B)", s.split("/")[0].strip())
    v, u = float(m.group(1)), m.group(2)
    return v * {"KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "kB": 1 / 1024, "MB": 1, "GB": 1024}[u]


def phase(name: str) -> None:
    r = json.loads((d / f"{name}.json").read_text())
    print(f"\n### {name}\n")
    print(
        f"workers={r['workers']} ramp_s={r['ramp_s']} think_s={r['think_s']} duration_s={r['duration_s']} wall_s={r['wall_s']}"
    )
    print(
        f"requests={r['requests']} throughput={r['throughput_rps']} rps status={r['status_mix']} error_rate={r['error_rate']}"
    )
    print(f"served_clip={r['served_clip']} abstained={r['abstained']}\n")
    print("| slice | n | p50 s | p95 s | p99 s | max s |\n|---|---|---|---|---|---|")
    for k in ("latency_s_all_200", "latency_s_in_corpus", "latency_s_out_of_corpus"):
        x = r[k]
        print(
            f"| {k.replace('latency_s_', '')} | {x['n']} | {x['p50']} | {x['p95']} | {x['p99']} | {x['max']} |"
        )
    print("\n| minute | n | p50 | p95 | p99 |\n|---|---|---|---|---|")
    for m, x in r["per_minute"].items():
        print(f"| {m} | {x['n']} | {x['p50']} | {x['p95']} | {x['p99']} |")


for n in ("ramp", "soak"):
    if (d / f"{n}.json").exists():
        phase(n)

rows = defaultdict(list)
for ts, name, cpu, mem, _pct in csv.reader((d / "docker_stats.csv").open()):
    rows[re.sub(r"^amg-obsload-\d+-|-1$", "", name)].append(
        (int(ts), float(cpu.rstrip("%")), mem_mib(mem))
    )
print("\n### container CPU / memory (docker stats, 10 s samples, ramp+soak)\n")
print(
    "| container | samples | cpu% mean | cpu% max | mem MiB first | mem MiB max | mem MiB last |\n|---|---|---|---|---|---|---|"
)
for k, v in sorted(rows.items()):
    c = [x[1] for x in v]
    m = [x[2] for x in v]
    print(
        f"| {k} | {len(v)} | {statistics.fmean(c):.1f} | {max(c):.1f} | {m[0]:.0f} | {max(m):.0f} | {m[-1]:.0f} |"
    )
api = rows.get("seeker-api", [])
if api:
    t0 = api[0][0]
    print("\n| t (min) | seeker-api cpu% | seeker-api mem MiB |\n|---|---|---|")
    last = -1
    for ts, c, m in api:
        b = (ts - t0) // 300
        if b != last:
            print(f"| {(ts - t0) / 60:.0f} | {c:.1f} | {m:.0f} |")
            last = b
