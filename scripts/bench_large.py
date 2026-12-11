#!/usr/bin/env python3
"""Benchmark the 16-bus x 128-peripheral scale sample over HTTP.

Measures the acceptance workload from the task:

  * 32 slots concurrently submit orders that stop one bus each and add the
    canonical shared + exclusive reservation regions;
  * single-slot query, dry-run precheck and export latency;
  * slot-list and base-detail latency;
  * optional comparison against a baseline-mode server.

Stdlib only.  Usage:

    python3 scripts/bench_large.py http://127.0.0.1:8000
    python3 scripts/bench_large.py http://127.0.0.1:8012 --baseline-url http://127.0.0.1:8011

The script creates its own base/slots (fixed ids under a unique base name)
so it is safe to run repeatedly.
"""

from __future__ import annotations

import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

SAMPLE_ID = "valid-v17-16bus-128dev"
BUS_BASE = 0x10000000
BUS_STRIDE = 0x01000000
SHARED = ("dma-pool", 0x90000000, 0x02000000)
EXCL_BASE = 0x94000000
EXCL_STRIDE = 0x01000000
EXCL_SIZE = 0x00800000
N_SLOTS = 32


def request(method: str, url: str, payload: Any = None, raw: bytes = None,
            ctype: str = "application/json", timeout: float = 120.0) -> Tuple[int, Any, Dict[str, str], float]:
    data = None
    headers = {}
    if raw is not None:
        data = raw
        headers["Content-Type"] = ctype
    elif payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            dt = (time.perf_counter() - t0) * 1000
            ct = r.headers.get("Content-Type", "")
            hdrs = {k: v for k, v in r.headers.items()}
            if "json" in ct:
                return r.status, json.loads(body.decode()), hdrs, dt
            return r.status, body, hdrs, dt
    except urllib.error.HTTPError as e:
        body = e.read()
        dt = (time.perf_counter() - t0) * 1000
        ct = e.headers.get("Content-Type", "")
        try:
            parsed = json.loads(body.decode()) if "json" in ct else body
        except Exception:
            parsed = body
        return e.code, parsed, dict(e.headers), dt


def pct(sorted_vals: List[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def stats(vals: List[float]) -> Dict[str, float]:
    s = sorted(vals)
    return {"n": len(vals), "min": round(min(vals), 1), "avg": round(statistics.mean(vals), 1),
            "p50": round(pct(s, 50), 1), "p95": round(pct(s, 95), 1), "max": round(max(vals), 1)}


def workload_ops(i: int) -> List[Dict[str, Any]]:
    bus = f"/bus@{BUS_BASE + (i % 16) * BUS_STRIDE:x}"
    return [
        {"op": "set_status", "node": bus, "status": "disabled"},
        {"op": "put_reservation", "name": SHARED[0], "mode": "shared",
         "start": SHARED[1], "size": SHARED[2]},
        {"op": "put_reservation", "name": f"slot-excl-{i:02d}", "mode": "exclusive",
         "start": EXCL_BASE + i * EXCL_STRIDE, "size": EXCL_SIZE},
    ]


def run_bench(base_url: str, label: str) -> Dict[str, Any]:
    api = base_url.rstrip("/") + "/api/v1"
    st, health, _, _ = request("GET", base_url.rstrip("/") + "/healthz")
    mode = health.get("mode", "?") if isinstance(health, dict) else "?"
    pid = health.get("pid") if isinstance(health, dict) else None
    print(f"\n===== {label}: {base_url} (http {st}, pid={pid}, mode={mode}) =====")

    tag = f"bench-{int(time.time()) % 100000}"
    st, r, _, _ = request("POST", f"{api}/bases",
                          {"sample_id": SAMPLE_ID, "name": f"{tag}-large"})
    assert st == 201, (st, r)
    bid = r["base"]["id"]
    print(f"created base {bid} ({r['base']['counts']})")

    slot_ids = [f"{tag}-s{i:02d}" for i in range(N_SLOTS)]
    for sid in slot_ids:
        st, r, _, _ = request("POST", f"{api}/bases/{bid}/slots", {"slot_id": sid})
        assert st == 201, (st, r)
    print(f"bound {N_SLOTS} slots")

    # ---- concurrent order burst (the acceptance workload) ----
    barrier = threading.Barrier(N_SLOTS)
    lat: List[float] = []
    statuses: Dict[int, int] = {}
    errors: List[Any] = []
    lock = threading.Lock()

    def one_order(idx: int) -> Tuple[int, float]:
        barrier.wait()
        st, resp, _, dt = request("POST", f"{api}/slots/{slot_ids[idx]}/orders",
                                  {"operations": workload_ops(idx)}, timeout=180)
        with lock:
            lat.append(dt)
            statuses[st] = statuses.get(st, 0) + 1
            if st != 200:
                errors.append((idx, st, resp))
        return st, dt

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=N_SLOTS) as ex:
        list(ex.map(one_order, range(N_SLOTS)))
    wall = (time.perf_counter() - t0) * 1000
    print(f"[burst 32 concurrent orders] wall={wall:.0f} ms  per-request={stats(lat)}")
    print(f"  statuses={statuses}")
    if errors:
        print("  ERRORS:", errors[:3])
    assert not errors, errors[:2]

    # ---- read latency probes ----
    def probe_get_slot(i: int) -> float:
        _, _, _, dt = request("GET", f"{api}/slots/{slot_ids[i % N_SLOTS]}")
        return dt

    def probe_dryrun(i: int) -> float:
        # A harmless precheck in high free RAM, disjoint from the bench
        # shared/exclusive pools (which end below 0xB4000000).
        ops = [{"op": "put_reservation", "name": f"dry-{i}-{int(time.time()*1000)%100000}",
                "mode": "shared", "start": 0xC0000000 + (i % 12) * 0x00100000,
                "size": 0x00100000}]
        _, resp, _, dt = request("POST", f"{api}/slots/{slot_ids[i]}/dry-run",
                                 {"operations": ops})
        if not (isinstance(resp, dict) and resp.get("ok")):
            print(f"  dry-run probe {i} unexpected: {str(resp)[:200]}")
        return dt

    def probe_export(i: int) -> float:
        _, body, _, dt = request("GET", f"{api}/slots/{slot_ids[i % N_SLOTS]}/dtb")
        assert isinstance(body, bytes) and body[:4] == b"\xd0\x0d\xfe\xed"
        return dt

    for name, fn, rounds in (("get-slot", probe_get_slot, 20),
                             ("dry-run", probe_dryrun, 20),
                             ("export-dtb", probe_export, 20)):
        vals = [fn(i) for i in range(rounds)]
        print(f"[{name}] x{rounds} {stats(vals)}")
        if name == "get-slot":
            get_slot_stats = stats(vals)
        elif name == "dry-run":
            dry_run_stats = stats(vals)
        else:
            export_stats = stats(vals)

    t0 = time.perf_counter()
    st, lst, _, _ = request("GET", f"{api}/slots?base_id={bid}", timeout=120)
    list_ms = (time.perf_counter() - t0) * 1000
    assert st == 200
    print(f"[slot-list 32 views] {list_ms:.0f} ms (response {len(json.dumps(lst))//1024} KiB)")

    t0 = time.perf_counter()
    st, detail, _, _ = request("GET", f"{api}/bases/{bid}", timeout=120)
    detail_ms = (time.perf_counter() - t0) * 1000
    assert st == 200
    print(f"[base-detail] {detail_ms:.0f} ms (tree nodes={len(detail['base']['tree'])})")

    st, diag, _, _ = request("GET", f"{api}/diagnostics")
    print(f"[diagnostics] mode={diag.get('mode')} pid={diag.get('pid')} "
          f"in_flight={diag.get('in_flight')} errors={diag.get('errors', {}).get('server_5xx')}")
    tm = diag.get("timings_ms", {})
    for stage in ("parse", "arbitration", "export"):
        if stage in tm:
            print(f"  timing {stage}: avg={tm[stage]['avg_ms']}ms p95={tm[stage]['p95_ms']} "
                  f"max={tm[stage]['max_ms']} count={tm[stage]['count']}")
    print(f"  rss_mib={diag.get('memory', {}).get('rss_mib')}")

    # cleanup
    for sid in slot_ids:
        request("DELETE", f"{api}/slots/{sid}")
    request("DELETE", f"{api}/bases/{bid}")

    return {"label": label, "mode": mode, "pid": pid, "burst_wall_ms": wall,
            "burst_per_request": stats(lat), "get_slot": get_slot_stats,
            "dry_run": dry_run_stats, "export": export_stats,
            "slot_list_ms": list_ms, "base_detail_ms": detail_ms, "diagnostics": diag}


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    primary = sys.argv[1]
    result = run_bench(primary, "primary")
    baseline_url = None
    if "--baseline-url" in sys.argv:
        baseline_url = sys.argv[sys.argv.index("--baseline-url") + 1]
    if baseline_url:
        b = run_bench(baseline_url, "baseline")
        o = result
        print("\n===== RATIO (optimized / baseline) =====")
        print(f"burst wall: {o['burst_wall_ms']:.0f} ms vs {b['burst_wall_ms']:.0f} ms "
              f"-> {b['burst_wall_ms'] / max(o['burst_wall_ms'], 1):.1f}x faster")
        print(f"burst max latency: {o['burst_per_request']['max']} ms vs "
              f"{b['burst_per_request']['max']} ms")
        print(f"slot-list: {o['slot_list_ms']:.0f} vs {b['slot_list_ms']:.0f} ms")
        print(f"base-detail: {o['base_detail_ms']:.0f} vs {b['base_detail_ms']:.0f} ms")
    print("\nBENCH DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
