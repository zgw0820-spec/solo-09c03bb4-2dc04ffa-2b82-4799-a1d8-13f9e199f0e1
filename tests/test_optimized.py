"""Tests for the scale sample, diagnostics/mode-switch API, cross-mode
equivalence (error offsets + exported bytes) and concurrency safety.

Run from the repository root:

    python3 -m unittest tests.test_optimized -v

The module spins the real threaded HTTP server in-process (ephemeral ports)
for both ``baseline`` and ``optimized`` services.  Standard library only.
"""

from __future__ import annotations

import base64
import gc
import json
import os
import struct
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dtbsvc.api import create_server
from dtbsvc.dtbparse import parse_document
from dtbsvc.runtime import Service
from dtbsvc.samples import (
    LARGE_BUS_COUNT,
    LARGE_PERIPHERALS_PER_BUS,
    SAMPLES,
    get_sample,
    large_slot_reservation,
    sample_bytes,
)

LARGE_ID = "valid-v17-16bus-128dev"
PID = os.getpid()


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _request(method: str, url: str, payload: Any = None, raw: bytes = None,
             ctype: str = "application/json", timeout: float = 60.0
             ) -> Tuple[int, Any, Dict[str, str]]:
    data = None
    headers: Dict[str, str] = {}
    if raw is not None:
        data = raw
        headers["Content-Type"] = ctype
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            ct = r.headers.get("Content-Type", "")
            if "json" in ct:
                return r.status, json.loads(body.decode("utf-8")), dict(r.headers)
            return r.status, body, dict(r.headers)
    except urllib.error.HTTPError as e:
        body = e.read()
        ct = e.headers.get("Content-Type", "")
        try:
            parsed = json.loads(body.decode("utf-8")) if "json" in ct else body
        except Exception:
            parsed = body
        return e.code, parsed, dict(e.headers)


class LiveService:
    """A real HTTP server backed by an explicit Service (chosen mode)."""

    def __init__(self, mode: str = "baseline"):
        self.svc = Service(mode=mode)
        self.httpd = create_server("127.0.0.1", 0, store=self.svc)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}/api/v1"
        self.root = f"http://127.0.0.1:{self.port}"

    def call(self, method: str, path: str, payload: Any = None, **kw):
        url = path if path.startswith("http") else f"{self.base}{path}"
        return _request(method, url, payload, **kw)

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        gc.collect()


def _large_workload(i: int) -> list:
    return [
        {"op": "set_status", "node": f"/bus@{0x10000000 + (i % 16) * 0x01000000:x}",
         "status": "disabled"},
        {"op": "put_reservation", "name": "dma-pool", "mode": "shared",
         "start": 0x90000000, "size": 0x02000000},
        {"op": "put_reservation", **large_slot_reservation(i)},
    ]


# ---------------------------------------------------------------------------
# 1. The shipped scale sample is legal and matches the 16x128 spec
# ---------------------------------------------------------------------------


class TestLargeScaleSample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = sample_bytes(LARGE_ID)
        cls.doc = parse_document(cls.data)

    def test_registered_and_catalog_spec(self):
        ids = {s.id for s in SAMPLES}
        self.assertIn(LARGE_ID, ids)
        s = get_sample(LARGE_ID)
        self.assertIsNotNone(s.spec)
        self.assertEqual(s.spec["buses"], LARGE_BUS_COUNT)
        self.assertEqual(s.spec["peripherals_per_bus"], LARGE_PERIPHERALS_PER_BUS)
        self.assertEqual(s.spec["peripheral_total"], LARGE_BUS_COUNT * LARGE_PERIPHERALS_PER_BUS)

    def test_legal_blob(self):
        self.assertTrue(self.doc.ok, [d.to_dict() for d in self.doc.errors][:10])

    def test_16_buses_each_128_peripherals(self):
        buses = [n for n in self.doc.nodes
                 if n.parent is self.doc.root and n.name.startswith("bus@")]
        self.assertEqual(len(buses), 16)
        for b in buses:
            devs = [c for c in b.children if c.name.startswith("dev@")]
            self.assertEqual(len(devs), 128, b.path)

    def test_unique_nonzero_phandles(self):
        vals = [struct.unpack(">I", p.value)[0]
                for n in self.doc.nodes for p in n.props
                if p.name == "phandle" and p.length == 4]
        self.assertGreaterEqual(len(vals), 2000)
        self.assertEqual(len(vals), len(set(vals)))
        self.assertNotIn(0, vals)

    def test_memory_contains_firmware_and_regs_non_overlapping(self):
        from dtbsvc.dtbparse import build_address_map
        am = build_address_map(self.doc)
        mem = next(i for i in am.memory_intervals if i.path == "/memory@80000000")
        self.assertEqual((mem.address, mem.end), (0x80000000, 0x100000000))
        fw = next(i for i in am.intervals if i.path == "/firmware@80000000")
        self.assertTrue(mem.address <= fw.address and fw.end <= mem.end)
        # Every peripheral reg is pairwise disjoint (the sample is the legal
        # same-spec fixture the acceptance workload is built against).
        peris = [i for i in am.intervals if i.path.startswith("/bus@")]
        ordered = sorted(peris, key=lambda i: (i.address, i.end))
        for a, b in zip(ordered, ordered[1:]):
            self.assertFalse(a.end > b.address, f"overlap {a.path} {b.path}")
        self.assertEqual(len(peris), 16 * 128)


# ---------------------------------------------------------------------------
# 2. Diagnostics + hot mode switch (PID stable, state continues)
# ---------------------------------------------------------------------------


class TestDiagnosticsAndModeSwitch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = LiveService("baseline")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def test_health_reports_pid_and_default_baseline(self):
        st, h, _ = self.srv.call("GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(h["pid"], PID)
        self.assertEqual(h["mode"], "baseline")

    def test_diagnostics_shape(self):
        # create some traffic first
        st, r, _ = self.srv.call("POST", "/bases", {"sample_id": "valid-minimal", "name": "diag"})
        self.assertEqual(st, 201, r)
        bid = r["base"]["id"]
        self.srv.call("POST", f"/bases/{bid}/slots", {"slot_id": "d1"})
        self.srv.call("POST", "/slots/d1/orders",
                      {"operations": [{"op": "set_property", "node": "/", "name": "x", "value": "y"}]})
        st, d, _ = self.srv.call("GET", "/diagnostics")
        self.assertEqual(st, 200)
        for key in ("pid", "mode", "in_flight", "errors", "timings_ms", "memory", "state"):
            self.assertIn(key, d)
        self.assertEqual(d["pid"], PID)
        self.assertEqual(d["mode"], "baseline")
        self.assertGreaterEqual(d["errors"]["server_5xx"], 0)
        for stage in ("parse", "arbitration", "export"):
            self.assertIn(stage, d["timings_ms"])
            self.assertIn("avg_ms", d["timings_ms"][stage])
        self.assertIn("rss_mib", d["memory"])
        self.assertEqual(d["state"]["bases"], 1)
        self.assertEqual(d["state"]["slots"], 1)

    def test_mode_switch_pid_unchanged_state_continues_and_invalid_rejected(self):
        st, r, _ = self.srv.call("POST", "/bases", {"sample_id": "valid-v17", "name": "switch"})
        self.assertEqual(st, 201, r)
        bid = r["base"]["id"]
        self.srv.call("POST", f"/bases/{bid}/slots", {"slot_id": "sw1"})
        ops = [{"op": "set_status", "node": "/soc@10000000/i2c@10030000", "status": "disabled"}]
        st, r, _ = self.srv.call("POST", "/slots/sw1/orders", {"operations": ops})
        self.assertEqual(st, 200, r)
        # baseline -> optimized
        st, sw, _ = self.srv.call("POST", "/diagnostics/mode", {"mode": "optimized"})
        self.assertEqual(st, 200, sw)
        self.assertEqual(sw["previous_mode"], "baseline")
        self.assertEqual(sw["mode"], "optimized")
        self.assertEqual(sw["pid"], PID)
        # committed state still visible and the same change is present
        st, s, _ = self.srv.call("GET", "/slots/sw1")
        self.assertEqual(st, 200)
        self.assertTrue(any(c["property"] == "status" and c["deleted"] is False
                            and c["value"].get("value") == "disabled" for c in s["slot"]["changes"]))
        # optimized order works and exports
        st, r, _ = self.srv.call("POST", "/slots/sw1/orders", {"operations": [
            {"op": "put_reservation", "name": "sw-pool", "mode": "shared",
             "start": 0x88000000, "size": 0x100000}]})
        self.assertEqual(st, 200, r)
        st, dtb, _ = self.srv.call("GET", "/slots/sw1/dtb")
        self.assertEqual(st, 200)
        self.assertIsInstance(dtb, bytes)
        self.assertEqual(dtb[:4], struct.pack(">I", 0xD00DFEED))
        self.assertTrue(parse_document(dtb).ok)
        # rollback alias -> baseline, same PID, state continues
        st, sw, _ = self.srv.call("POST", "/diagnostics/mode", {"mode": "rollback"})
        self.assertEqual(st, 200, sw)
        self.assertEqual(sw["mode"], "baseline")
        self.assertEqual(sw["pid"], PID)
        st, mp, _ = self.srv.call("GET", f"/bases/{bid}/reservations")
        self.assertEqual(st, 200)
        names = {(x["slot_id"], x["name"]) for x in mp["regions"]}
        self.assertIn(("sw1", "sw-pool"), names)
        # invalid mode -> 400
        st, bad, _ = self.srv.call("POST", "/diagnostics/mode", {"mode": "nope"})
        self.assertEqual(st, 400)
        self.assertEqual(bad["error"]["code"], "bad_mode")
        # cleanup
        self.srv.call("DELETE", "/slots/sw1")
        self.srv.call("DELETE", f"/bases/{bid}")


# ---------------------------------------------------------------------------
# 3. Baseline vs optimized: identical error offsets and byte-identical exports
# ---------------------------------------------------------------------------

MUTATION_CASES = [
    ("reg-malformed", [{"op": "set_property", "node": "/bus@10000000/dev@10000000",
                        "name": "reg", "value": {"type": "bytes", "hex": "0001"}}]),
    ("reg-zero", [{"op": "set_property", "node": "/bus@10000000/dev@10000000",
                   "name": "reg", "value": {"type": "u32", "values": [0x10000000, 0]}}]),
    ("reg-overflow", [{"op": "set_property", "node": "/bus@10000000/dev@10000000",
                       "name": "reg", "value": {"type": "u32", "values": [0xFFFFFFFF, 0x10]}}]),
    ("phandle-badlen", [{"op": "set_property", "node": "/bus@10000000/dev@10000000",
                         "name": "phandle", "value": {"type": "bytes", "hex": "0000"}}]),
    ("phandle-zero", [{"op": "set_property", "node": "/bus@10000000/dev@10000000",
                       "name": "phandle", "value": 0}]),
    ("phandle-dup", [{"op": "set_property", "node": "/bus@10000000/dev@10001000",
                      "name": "phandle", "value": 0x00010000}]),
    ("status-delete", [{"op": "remove_property", "node": "/bus@10000000", "name": "status"}]),
    ("reg-delete", [{"op": "remove_property", "node": "/bus@10000000/dev@10000000", "name": "reg"}]),
    ("phandle-delete", [{"op": "remove_property", "node": "/bus@10000000/dev@10000000", "name": "phandle"}]),
    ("status-disable", [{"op": "set_status", "node": "/bus@10000000", "status": "disabled"}]),
    ("node-missing", [{"op": "set_status", "node": "/no-such-node", "status": "okay"}]),
]


def _normalize_errors(errors):
    text = json.dumps(errors, sort_keys=True, default=str)
    import re
    text = re.sub(r"base-[0-9a-f]{12}", "base-X", text)
    return json.loads(text)


class TestModeEquivalenceLarge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_srv = LiveService("baseline")
        cls.opt_srv = LiveService("optimized")
        cls.bid_b = cls._make_base(cls.base_srv)
        cls.bid_o = cls._make_base(cls.opt_srv)
        for srv in (cls.base_srv, cls.opt_srv):
            st, r, _ = srv.call("POST", f"/bases/{cls._bid(srv)}/slots", {"slot_id": "eq"})
            assert st == 201, r

    @staticmethod
    def _bid(srv: LiveService) -> str:
        return getattr(srv, "_bid_cache", None) or ""

    @classmethod
    def _make_base(cls, srv: LiveService) -> str:
        st, r, _ = srv.call("POST", "/bases", {"sample_id": LARGE_ID, "name": "equiv"})
        assert st == 201, r
        bid = r["base"]["id"]
        srv._bid_cache = bid  # type: ignore[attr-defined]
        return bid

    @classmethod
    def tearDownClass(cls):
        cls.base_srv.stop()
        cls.opt_srv.stop()

    def _order(self, srv: LiveService, ops):
        return srv.call("POST", "/slots/eq/orders", {"operations": ops})

    def test_mutation_error_offsets_identical(self):
        for label, ops in MUTATION_CASES:
            sb, rb, _ = self._order(self.base_srv, ops)
            so, ro, _ = self._order(self.opt_srv, ops)
            self.assertEqual(sb, so, f"[{label}] status {sb} vs {so}")
            if sb == 422:
                self.assertEqual(_normalize_errors(rb.get("errors")),
                                 _normalize_errors(ro.get("errors")),
                                 msg=f"[{label}] error mismatch\n"
                                     f"B={json.dumps(rb.get('errors'), ensure_ascii=False)[:800]}\n"
                                     f"O={json.dumps(ro.get('errors'), ensure_ascii=False)[:800]}")
                offsets_b = [e.get("offset") for e in rb["errors"]]
                offsets_o = [e.get("offset") for e in ro["errors"]]
                self.assertEqual(offsets_b, offsets_o, f"[{label}] offsets differ")
            else:
                self.assertEqual(sb, 200, (label, rb))
                # Successful mutation: exported bytes must be identical.
                _, db, _ = self.base_srv.call("GET", "/slots/eq/dtb")
                _, do, _ = self.opt_srv.call("GET", "/slots/eq/dtb")
                self.assertEqual(db, do, f"[{label}] export bytes differ")
                # Reset the eq slot between cases via a fresh slot is not
                # possible (id fixed); use reset op to isolate cases.
                self.base_srv.call("POST", "/slots/eq/orders", {"operations": [{"op": "reset"}]})
                self.opt_srv.call("POST", "/slots/eq/orders", {"operations": [{"op": "reset"}]})

    def test_canonical_32_slot_workload_exports_identical(self):
        # Use dedicated slots per mode; compare every derived blob byte-for-byte.
        for i in range(32):
            sid = f"eqw{i:02d}"
            for srv, bid in ((self.base_srv, self.bid_b), (self.opt_srv, self.bid_o)):
                st, _, _ = srv.call("POST", f"/bases/{bid}/slots", {"slot_id": sid})
                self.assertIn(st, (201, 400))  # 400 only if rerun within process
            sb, rb, _ = self.base_srv.call("POST", f"/slots/eqw{i:02d}/orders",
                                           {"operations": _large_workload(i)})
            so, ro, _ = self.opt_srv.call("POST", f"/slots/eqw{i:02d}/orders",
                                          {"operations": _large_workload(i)})
            self.assertEqual(sb, 200, rb)
            self.assertEqual(so, 200, ro)
            _, db, _ = self.base_srv.call("GET", f"/slots/eqw{i:02d}/dtb")
            _, do, _ = self.opt_srv.call("GET", f"/slots/eqw{i:02d}/dtb")
            self.assertEqual(db, do, f"workload slot {i} export differs")
            self.assertTrue(parse_document(db).ok)


# ---------------------------------------------------------------------------
# 4. Concurrent bind/unbind + reads + writes: zero 5xx, one committed version
# ---------------------------------------------------------------------------


class TestConcurrencyOptimized(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = LiveService("optimized")
        st, r, _ = cls.srv.call("POST", "/bases", {"sample_id": LARGE_ID, "name": "conc"})
        assert st == 201, r
        cls.bid = r["base"]["id"]
        cls.slots = [f"c{i:02d}" for i in range(32)]
        for sid in cls.slots:
            st, r, _ = cls.srv.call("POST", f"/bases/{cls.bid}/slots", {"slot_id": sid})
            assert st == 201, r

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def test_32_concurrent_orders_all_commit(self):
        barrier = threading.Barrier(32)
        results: list = []
        lock = threading.Lock()

        def one(i):
            barrier.wait()
            st, r, _ = self.srv.call("POST", f"/slots/{self.slots[i]}/orders",
                                     {"operations": _large_workload(i)}, timeout=120)
            with lock:
                results.append((i, st))

        with ThreadPoolExecutor(max_workers=32) as ex:
            list(ex.map(one, range(32)))
        self.assertEqual(len(results), 32)
        bad = [x for x in results if x[1] != 200]
        self.assertEqual(bad, [])
        st, diag, _ = self.srv.call("GET", "/diagnostics")
        self.assertEqual(diag["errors"]["server_5xx"], 0)

    def test_mixed_bind_unbind_read_write_no_5xx_and_snapshot_consistent(self):
        stop = threading.Event()
        errors: list = []
        sha_mismatch: list = []

        # Dedicated consistency slot with a toggling status + free-region pool.
        st, _, _ = self.srv.call("POST", f"/bases/{self.bid}/slots", {"slot_id": "consist"})
        self.assertEqual(st, 201)

        def writer():
            k = 0
            while not stop.is_set():
                status = "okay" if k % 2 else "disabled"
                st, r, _ = self.srv.call("POST", "/slots/consist/orders", {"operations": [
                    {"op": "set_status", "node": "/bus@10000000", "status": status},
                    {"op": "put_reservation", "name": "consist-pool", "mode": "exclusive",
                     "start": 0x9E900000, "size": 0x00100000}]})
                if st not in (200, 422):
                    errors.append(("writer", st, r))
                k += 1

        def checker():
            import hashlib
            while not stop.is_set():
                # A single /export response must be one committed version:
                # its base64 payload hash must equal its advertised sha256.
                s1, exp, _ = self.srv.call("GET", "/slots/consist/export")
                if s1 == 200 and isinstance(exp, dict):
                    blob = base64.b64decode(exp["data_b64"])
                    if hashlib.sha256(blob).hexdigest() != exp["sha256"]:
                        sha_mismatch.append("export-sha")
                    if blob[:4] != struct.pack(">I", 0xD00DFEED):
                        sha_mismatch.append("export-magic")
                    if not parse_document(blob).ok:
                        sha_mismatch.append("export-invalid-dtb")
                # The /dtb download must match its own X-DTB-Sha256 header.
                s2, dtb, hdrs = self.srv.call("GET", "/slots/consist/dtb")
                if s2 == 200 and isinstance(dtb, bytes):
                    hdr_sha = next((v for k, v in hdrs.items() if k.lower() == "x-dtb-sha256"), None)
                    if hdr_sha and hdr_sha != hashlib.sha256(dtb).hexdigest():
                        sha_mismatch.append("dtb-header-sha")
                    if dtb[:4] != struct.pack(">I", 0xD00DFEED) or not parse_document(dtb).ok:
                        sha_mismatch.append("dtb-invalid")

        def reader():
            paths = [f"/slots/{self.slots[i % 32]}" for i in range(12)] + [
                "/slots", f"/slots?base_id={self.bid}", f"/bases/{self.bid}",
                f"/bases/{self.bid}/reservations", "/diagnostics",
                f"/slots/{self.slots[0]}/dtb"]
            k = 0
            while not stop.is_set():
                st, _, _ = self.srv.call("GET", paths[k % len(paths)], timeout=60)
                if st >= 500:
                    errors.append(("reader", st, paths[k % len(paths)]))
                k += 1

        def lifecycler(k):
            n = 0
            while not stop.is_set():
                sid = f"tmp-{k}-{n}"
                st, _, _ = self.srv.call("POST", f"/bases/{self.bid}/slots", {"slot_id": sid})
                if st == 201:
                    st, r, _ = self.srv.call("POST", f"/slots/{sid}/orders", {"operations": [
                        {"op": "put_reservation", "name": f"tmp-{k}", "mode": "shared",
                         "start": 0x9D000000 + (k % 3) * 0x100000, "size": 0x100000}]})
                    if st >= 500:
                        errors.append(("life-order", st, r))
                    self.srv.call("DELETE", f"/slots/{sid}")
                st, _, _ = self.srv.call("DELETE", f"/bases/{self.bid}")  # 409 expected
                if st not in (409, 200):
                    errors.append(("base-delete", st))
                n += 1

        threads = [threading.Thread(target=writer, daemon=True),
                   threading.Thread(target=checker, daemon=True)]
        threads += [threading.Thread(target=reader, daemon=True) for _ in range(4)]
        threads += [threading.Thread(target=lifecycler, args=(k,), daemon=True) for k in range(2)]
        for t in threads:
            t.start()
        time.sleep(6)
        stop.set()
        for t in threads:
            t.join(timeout=10)

        st, diag, _ = self.srv.call("GET", "/diagnostics")
        self.assertEqual(diag["errors"]["server_5xx"], 0, diag["errors"])
        self.assertEqual(errors, [])
        self.assertEqual(sha_mismatch, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
