"""Optimized (``optimized`` mode) slot engine.

Semantics are identical to :mod:`dtbsvc.engine` (the ``baseline`` mode):
the same operation application, the same byte-preserving renderer, the same
reservation/cross-slot rules and the same error dictionaries — this module
only (a) uses the sweep-line address map and (b) serves reads from immutable
per-committed-version snapshots with pre-serialized JSON and exported bytes.

Concurrency model
-----------------
* Each slot has its own lock so concurrent orders on DIFFERENT slots prepare
  their candidate tree in parallel; orders on the same slot are serialized in
  commit order (matching the baseline's sequential application semantics).
* Expensive candidate preparation (render / parse / address map / tree rules)
  runs without the global registry lock.  The cross-slot arbitration check and
  the copy-on-write commit then run together under the shared
  ``Store.lock`` (the same reentrant lock the baseline engine and bind/unbind
  use), making cross-slot conflict arbitration serializable: two concurrent
  conflicting reservations can never both commit.
* A committed ``Slot`` publishes fresh ``changes``/``reservations`` dicts
  (copy-on-write); caches are keyed by ``order_count`` plus dict identity,
  so a reader always observes one complete committed version — never a mix of
  new attributes and old address analysis.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .addrfast import build_address_map_fast
from .dtbformat import render_derived
from .dtbparse import AddressMap, Diagnostic, parse_document
from .engine import (
    OrderRejected,
    Slot,
    Base,
    _apply_operations,
    _check_cross_slot,
    analysis_from_address_map,
    reservation_tree_errors,
    slot_view,
    utc_now_iso,
)
from .metrics import Metrics


@dataclass
class SlotCache:
    version: int
    changes_id: int
    reservations_id: int
    view_bytes: bytes          # JSON of the slot view object (inner, no wrapper)
    dtb_bytes: bytes           # exact exported derived .dtb for this version
    sha256: str


@dataclass
class BaseDetailCache:
    view_bytes: bytes          # JSON of base_view(detailed=True) without dynamic slot keys


@dataclass
class ValidationArtifact:
    """Reusable parse + address-map result for one rendered candidate blob.

    Only the compact interval/diagnostic model is retained; the serialized
    view analysis is rebuilt per order so the content cache stays small.
    """

    parse_ok: bool
    parse_diags: List[Diagnostic]
    am: AddressMap


def compose_order_body(result: Dict[str, Any], view_bytes: bytes) -> bytes:
    """Serialize an order success response using the already-encoded slot view.

    Produces the same JSON object/key order as ``json.dumps(result)`` but
    avoids a second full serialization of the large ``slot.effective`` view
    (the caller passes the cached ``view_bytes``).
    """
    head = json.dumps(
        {"ok": result["ok"], "dry_run": result["dry_run"], "applied": result["applied"]},
        ensure_ascii=False, default=str,
    ).encode("utf-8")
    derived = json.dumps(result["derived"], ensure_ascii=False).encode("utf-8")
    # head[:-1] drops the head object's closing brace (the envelope stays open);
    # the final two braces close the derived object and the envelope.
    return (head[:-1] + b',"slot":' + view_bytes
            + b',"derived":{' + derived[1:-1] + b'}}')


class FastEngine:
    mode = "optimized"
    VALIDATION_CACHE_MAX = 24

    def __init__(self, store, metrics: Metrics) -> None:
        self.store = store
        self.metrics = metrics
        self._slot_cache: Dict[str, SlotCache] = {}
        self._base_cache: Dict[str, BaseDetailCache] = {}
        self._cache_lock = threading.RLock()
        self._slot_locks_guard = threading.Lock()
        self._slot_locks: Dict[str, threading.Lock] = {}
        # Content-addressed candidate validation cache: many slots in a
        # burst render byte-identical candidates (e.g. the same bus stop),
        # so the expensive parse + address map is evaluated once per blob.
        self._validation: "OrderedDict[Tuple[str, str], ValidationArtifact]" = OrderedDict()
        self._validation_lock = threading.Lock()

    # ------------------------------------------------------------------ locks
    def _slot_lock(self, slot_id: str) -> threading.Lock:
        with self._slot_locks_guard:
            lock = self._slot_locks.get(slot_id)
            if lock is None:
                lock = threading.Lock()
                self._slot_locks[slot_id] = lock
            return lock

    # ------------------------------------------------------------------ cache
    def forget_slot(self, slot_id: str) -> None:
        with self._cache_lock:
            self._slot_cache.pop(slot_id, None)

    def forget_base(self, base_id: str) -> None:
        with self._cache_lock:
            self._base_cache.pop(base_id, None)
            for sid in [s.id for s in list(self._slot_cache.keys())]:
                # Slot caches are normally removed at unbind; sweep any stale ones.
                slot = self.store.slots.get(sid)
                if slot is None or slot.base_id == base_id:
                    self._slot_cache.pop(sid, None)
        with self._validation_lock:
            for key in [k for k in list(self._validation.keys()) if k[0] == base_id]:
                self._validation.pop(key, None)

    def _cache_fresh(self, slot: Slot, cache: Optional[SlotCache]) -> bool:
        return (
            cache is not None
            and cache.version == slot.order_count
            and cache.changes_id == id(slot.changes)
            and cache.reservations_id == id(slot.reservations)
        )

    def build_slot_cache(self, slot: Slot, base: Base) -> SlotCache:
        """Render + validate + view for the slot's CURRENT committed state."""
        with self.metrics.timer("export", self.mode):
            data = render_derived(base.doc, slot.changes)
        with self.metrics.timer("parse", self.mode):
            doc = parse_document(data, keep_stream=False)
        if doc.ok:
            with self.metrics.timer("arbitration", self.mode):
                am = build_address_map_fast(doc)
            analysis = analysis_from_address_map(am)
            view = slot_view(slot, base, analysis_if_available=analysis)
        else:
            # Committed state is always valid; keep a defensive consistent view.
            view = slot_view(slot, base)
        view_bytes = json.dumps(view, ensure_ascii=False, default=str).encode("utf-8")
        cache = SlotCache(
            version=slot.order_count,
            changes_id=id(slot.changes),
            reservations_id=id(slot.reservations),
            view_bytes=view_bytes,
            dtb_bytes=data,
            sha256=hashlib.sha256(data).hexdigest(),
        )
        with self._cache_lock:
            self._slot_cache[slot.id] = cache
        return cache

    def get_slot_cache(self, slot: Slot, base: Base) -> SlotCache:
        with self._cache_lock:
            cache = self._slot_cache.get(slot.id)
        if self._cache_fresh(slot, cache):
            return cache
        return self.build_slot_cache(slot, base)

    def cached_view_bytes(self, slot_id: str) -> Optional[bytes]:
        with self._cache_lock:
            cache = self._slot_cache.get(slot_id)
            return cache.view_bytes if cache is not None else None

    def _resolve(self, slot_id: str) -> Tuple[Slot, Base]:
        # Short registry critical section; heavy work happens without the lock.
        with self.store.lock:
            slot = self.store.slots.get(slot_id)
            if slot is None:
                from .engine import NotFound
                raise NotFound("slot", slot_id)
            base = self.store.bases.get(slot.base_id)
            if base is None:
                from .engine import NotFound
                raise NotFound("base", slot.base_id)
            return slot, base

    def slot_view_bytes(self, slot_id: str) -> bytes:
        slot, base = self._resolve(slot_id)
        return self.get_slot_cache(slot, base).view_bytes

    def list_slot_view_bytes(self, base_id: Optional[str] = None) -> List[Tuple[str, bytes]]:
        with self.store.lock:
            slots = [s for s in sorted(self.store.slots.values(), key=lambda s: s.id)
                     if base_id is None or s.base_id == base_id]
            bases = dict(self.store.bases)
        out: List[Tuple[str, bytes]] = []
        for s in slots:
            base = bases.get(s.base_id)
            if base is None:
                continue
            out.append((s.id, self.get_slot_cache(s, base).view_bytes))
        return out

    def slot_dtb(self, slot_id: str) -> Tuple[bytes, str]:
        slot, base = self._resolve(slot_id)
        cache = self.get_slot_cache(slot, base)
        return cache.dtb_bytes, cache.sha256

    def base_detail_inner_bytes(self, base: Base) -> bytes:
        with self._cache_lock:
            cached = self._base_cache.get(base.id)
        if cached is not None:
            return cached.view_bytes
        from .engine import base_view
        with self.metrics.timer("base_detail", self.mode):
            am = build_address_map_fast(base.doc)
            view = base_view(base, detailed=True, am=am)
            # Dynamic per-slot fields are composed by the facade per request.
            view.pop("slot_count", None)
            view.pop("in_use", None)
        view_bytes = json.dumps(view, ensure_ascii=False, default=str).encode("utf-8")
        with self._cache_lock:
            self._base_cache[base.id] = BaseDetailCache(view_bytes=view_bytes)
        return view_bytes

    # ----------------------------------------------------------------- orders
    def _validate_candidate(self, base: Base, derived_bytes: bytes) -> ValidationArtifact:
        """Parse + fast address-map a rendered candidate, cached by content.

        The cache stores only the lightweight diagnostic/interval model (not
        the full token stream); entries are bounded with LRU eviction.
        """
        key = (base.id, hashlib.sha256(derived_bytes).hexdigest())
        with self._validation_lock:
            artifact = self._validation.get(key)
            if artifact is not None:
                self._validation.move_to_end(key)
                return artifact

        with self.metrics.timer("parse", self.mode):
            doc = parse_document(derived_bytes, keep_stream=False)
        with self.metrics.timer("arbitration", self.mode):
            am = build_address_map_fast(doc)
        artifact = ValidationArtifact(parse_ok=doc.ok, parse_diags=list(doc.errors), am=am)

        with self._validation_lock:
            self._validation[key] = artifact
            self._validation.move_to_end(key)
            while len(self._validation) > self.VALIDATION_CACHE_MAX:
                self._validation.popitem(last=False)
        return artifact

    def submit_order(self, slot_id: str, operations: List[Dict[str, Any]],
                     dry_run: bool = False) -> Dict[str, Any]:
        t_total = time.perf_counter()
        slot_lock = self._slot_lock(slot_id)
        with slot_lock:
            slot, base = self._resolve(slot_id)

            if not isinstance(operations, list) or not operations:
                self.metrics.stage("order_total", self.mode).record(
                    (time.perf_counter() - t_total) * 1000.0)
                raise OrderRejected(
                    [{"code": "empty_order",
                      "reason": "'operations' must be a non-empty list"}])

            # ---- Phase 1: local candidate preparation (no global lock) ----
            candidate_changes, candidate_res, op_errors, applied = _apply_operations(
                base, slot, operations)

            semantic_errors: List[Dict[str, Any]] = []
            tree_errors: List[Dict[str, Any]] = []
            derived_bytes: Optional[bytes] = None
            analysis: Dict[str, Any] = {}
            candidate_valid = False
            prepare_failed: Optional[Exception] = None

            if not op_errors:
                try:
                    with self.metrics.timer("export", self.mode):
                        derived_bytes = render_derived(base.doc, candidate_changes)
                    artifact = self._validate_candidate(base, derived_bytes)
                    if not artifact.parse_ok:
                        for d in artifact.parse_diags:
                            semantic_errors.append({
                                "code": "derived_tree_invalid",
                                "reason": f"rendered derived DTB failed validation: {d.reason}",
                                "offset": d.offset,
                                "details": d.details,
                            })
                    else:
                        candidate_valid = True
                        with self.metrics.timer("arbitration", self.mode):
                            tree_errors = reservation_tree_errors(artifact.am, candidate_res)
                            analysis = analysis_from_address_map(artifact.am)
                        semantic_errors.extend(tree_errors)
                except Exception as exc:  # defensive: engine bug must not kill server
                    prepare_failed = exc
                    semantic_errors.append({"code": "order_processing_error",
                                            "reason": f"{type(exc).__name__}: {exc}"})

            # ---- Phase 2: serializable cross-slot arbitration + commit ----
            view: Optional[Dict[str, Any]] = None
            with self.store.lock:
                # The slot may have been unbound/rebound while phase 1 ran.
                current = self.store.slots.get(slot_id)
                if current is not slot:
                    from .engine import NotFound
                    self.metrics.stage("order_total", self.mode).record(
                        (time.perf_counter() - t_total) * 1000.0)
                    raise NotFound("slot", slot_id)

                cross_errors: List[Dict[str, Any]] = []
                if not op_errors and candidate_valid and prepare_failed is None:
                    cross_errors = _check_cross_slot(
                        self.store, base.id, slot.id, candidate_res)
                    semantic_errors.extend(cross_errors)

                all_errors = op_errors + semantic_errors
                if all_errors:
                    self.metrics.stage("order_total", self.mode).record(
                        (time.perf_counter() - t_total) * 1000.0)
                    raise OrderRejected(all_errors)

                if not dry_run:
                    # Copy-on-write publication, exactly like the baseline engine.
                    slot.changes = candidate_changes
                    slot.reservations = candidate_res
                    slot.order_count += 1
                    slot.last_order_at = utc_now_iso()
                    view = slot_view(slot, base, analysis_if_available=analysis)
                    view_bytes = json.dumps(view, ensure_ascii=False, default=str).encode("utf-8")
                    cache = SlotCache(
                        version=slot.order_count,
                        changes_id=id(slot.changes),
                        reservations_id=id(slot.reservations),
                        view_bytes=view_bytes,
                        dtb_bytes=derived_bytes or b"",
                        sha256=hashlib.sha256(derived_bytes or b"").hexdigest(),
                    )
                    with self._cache_lock:
                        self._slot_cache[slot.id] = cache
                else:
                    # Dry-run mirrors baseline: candidate analysis in the
                    # returned view while committed state stays untouched.
                    view = slot_view(slot, base, analysis_if_available=analysis)

            result = {
                "ok": True,
                "dry_run": dry_run,
                "applied": applied,
                "slot": view,
                "derived": {
                    "size": len(derived_bytes or b""),
                    "sha256": hashlib.sha256(derived_bytes or b"").hexdigest(),
                    "content_type": "application/octet-stream",
                    "download": f"/api/v1/slots/{slot.id}/dtb",
                },
            }
            self.metrics.stage("order_total", self.mode).record(
                (time.perf_counter() - t_total) * 1000.0)
            return result
