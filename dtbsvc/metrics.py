"""Lightweight, thread-safe runtime diagnostics and latency statistics.

The service exposes a read-only ``/api/v1/diagnostics`` snapshot built from
these counters.  All hot paths record stage timings (parse / arbitration /
export / view / ...) without any third-party dependency.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional


def _percentile(sorted_values: List[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    k = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = k - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


@dataclass
class StageStats:
    """Aggregated latency for one named pipeline stage (milliseconds)."""

    name: str
    count: int = 0
    total_ms: float = 0.0
    min_ms: float = 0.0
    max_ms: float = 0.0
    last_ms: float = 0.0
    samples: Deque[float] = field(default_factory=lambda: deque(maxlen=4096))
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, ms: float) -> None:
        with self.lock:
            self.count += 1
            self.total_ms += ms
            self.last_ms = ms
            if self.count == 1 or ms < self.min_ms:
                self.min_ms = ms
            if ms > self.max_ms:
                self.max_ms = ms
            self.samples.append(ms)

    def snapshot(self) -> Dict[str, float]:
        with self.lock:
            vals = sorted(self.samples)
            return {
                "count": self.count,
                "total_ms": round(self.total_ms, 3),
                "avg_ms": round(self.total_ms / self.count, 3) if self.count else 0.0,
                "last_ms": round(self.last_ms, 3),
                "min_ms": round(self.min_ms, 3),
                "max_ms": round(self.max_ms, 3),
                "p50_ms": round(_percentile(vals, 50), 3),
                "p95_ms": round(_percentile(vals, 95), 3),
                "p99_ms": round(_percentile(vals, 99), 3),
            }


class ModeTimer:
    """Context manager recording a stage duration (ms) for one engine mode."""

    __slots__ = ("stats", "t0")

    def __init__(self, metrics: "Metrics", name: str, mode: str):
        self.stats = metrics.stage(name, mode)
        self.t0 = 0.0

    def __enter__(self) -> "ModeTimer":
        self.t0 = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stats.record((time.perf_counter() - self.t0) * 1000.0)


class Metrics:
    """Process-wide counters plus per-mode stage latency tables."""

    STAGES = ("parse", "arbitration", "export", "order_total",
              "slot_view", "base_detail", "slot_list", "validate")

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.started_at = time.time()
        self.started_monotonic = time.perf_counter()
        self._lock = threading.Lock()
        self.in_flight = 0
        self.requests_total = 0
        self.status_classes: Dict[str, int] = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
        self.server_errors = 0          # HTTP 5xx responses
        self.order_rejections = 0       # 422 order_rejected
        self.validation_rejections = 0  # 422 dtb_validation_failed
        self.bad_requests = 0          # 400
        self.not_found = 0             # 404
        self.base_in_use = 0            # 409
        self.mode_switches = 0
        self.last_switch: Optional[Dict[str, object]] = None
        # Per-mode stage tables so baseline vs optimized timings stay visible
        # even after hot-switching back and forth.
        self._stages: Dict[str, Dict[str, StageStats]] = {
            mode: {name: StageStats(name) for name in self.STAGES}
            for mode in ("baseline", "optimized")
        }

    def stage(self, name: str, mode: Optional[str] = None) -> StageStats:
        mode = mode or "baseline"
        table = self._stages.setdefault(mode, {})
        if name not in table:
            table[name] = StageStats(name)
        return table[name]

    def timer(self, name: str, mode: str = "baseline") -> ModeTimer:
        return ModeTimer(self, name, mode)

    def begin_request(self) -> None:
        with self._lock:
            self.in_flight += 1
            self.requests_total += 1

    def end_request(self, status: Optional[int], error_code: Optional[str] = None) -> None:
        with self._lock:
            self.in_flight = max(0, self.in_flight - 1)
            if status is None:
                return
            cls = f"{status // 100}xx"
            if cls in self.status_classes:
                self.status_classes[cls] += 1
            if status >= 500:
                self.server_errors += 1
            elif status == 422:
                if error_code == "order_rejected":
                    self.order_rejections += 1
                elif error_code == "dtb_validation_failed":
                    self.validation_rejections += 1
            elif status == 400:
                self.bad_requests += 1
            elif status == 404:
                self.not_found += 1
            elif status == 409:
                self.base_in_use += 1

    def record_switch(self, previous: str, new: str, in_flight: int) -> None:
        with self._lock:
            self.mode_switches += 1
            self.last_switch = {
                "previous_mode": previous,
                "mode": new,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "monotonic_s": round(time.perf_counter() - self.started_monotonic, 3),
                "in_flight_at_switch": in_flight,
            }

    def snapshot(self, mode: str, state_counts: Optional[Dict[str, int]] = None) -> Dict[str, object]:
        with self._lock:
            in_flight = self.in_flight
            requests_total = self.requests_total
            classes = dict(self.status_classes)
            server_errors = self.server_errors
            order_rej = self.order_rejections
            val_rej = self.validation_rejections
            bad_req = self.bad_requests
            nf = self.not_found
            in_use = self.base_in_use
            switches = self.mode_switches
            last_switch = dict(self.last_switch) if self.last_switch else None
        stages: Dict[str, object] = {}
        for m, table in self._stages.items():
            # Always expose the canonical stages (zero counts on a fresh
            # process) so consumers can rely on parse/arbitration/export keys.
            stages[m] = {name: st.snapshot() for name, st in table.items()}
        rss_bytes = _read_rss_bytes()
        return {
            "pid": self.pid,
            "mode": mode,
            "available_modes": ["baseline", "optimized"],
            "mode_api": {"method": "POST", "path": "/api/v1/diagnostics/mode",
                         "body": {"mode": "baseline|optimized"}},
            "in_flight": in_flight,
            "requests_total": requests_total,
            "status_counts": classes,
            "errors": {
                "server_5xx": server_errors,
                "error_count": server_errors,
                "order_rejected_422": order_rej,
                "validation_rejected_422": val_rej,
                "bad_request_400": bad_req,
                "not_found_404": nf,
                "base_in_use_409": in_use,
                "total_error_responses": sum(classes.get(k, 0) for k in ("4xx", "5xx")),
            },
            "error_count": server_errors,
            "timings_ms": stages.get(mode, {}),
            "stages_by_mode_ms": stages,
            "mode_switches": switches,
            "last_mode_switch": last_switch,
            "state": state_counts or {},
            "memory": {
                "rss_bytes": rss_bytes,
                "rss_mib": round(rss_bytes / (1024 * 1024), 2) if rss_bytes else None,
            },
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(self.started_at)),
        }


def _read_rss_bytes() -> int:
    """Read resident set size from /proc (Linux); 0 on unsupported platforms."""
    try:
        with open("/proc/self/status", "r", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    return int(parts[1]) * 1024  # kB -> bytes
    except OSError:
        pass
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    except Exception:
        return 0


def reclaim_memory() -> Dict[str, int]:
    """Return freed allocator pages to the OS.

    The threaded burst allocates and frees many large JSON/DTB buffers;
    glibc/Python arenas otherwise keep those pages resident even though the
    objects are gone.  Running a GC pass plus ``malloc_trim`` keeps the
    process RSS close to the live working set.  Linux/glibc only; no-op
    elsewhere.  Safe to call from diagnostics/maintenance paths.
    """
    import gc
    before = _read_rss_bytes()
    gc.collect()
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass
    after = _read_rss_bytes()
    return {"rss_before_bytes": before, "rss_after_bytes": after,
            "reclaimed_bytes": max(0, before - after)}
