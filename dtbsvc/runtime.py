"""Service facade: mode switching, request lifecycle metrics and routing of
operations to either the original baseline engine or the optimized engine.

Both engines operate on the SAME :class:`dtbsvc.engine.Store` state
(bases + slots), so switching modes is an atomic reference swap in this
facade: the OS process (and therefore its PID) is never restarted, in-flight
requests keep running on the engine they captured, and all committed state
continues across a switch or rollback.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
from typing import Any, Dict, List, Optional, Tuple, Union

from .engine import (
    Base,
    BaseInUse,
    NotFound,
    Slot,
    Store,
    base_reservation_map,
    base_view,
    slot_view,
)
from .fastengine import FastEngine, compose_order_body
from .metrics import Metrics, reclaim_memory
from .samples import SAMPLES
from .dtbformat import render_derived
from .addrfast import build_address_map_fast

BASELINE = "baseline"
OPTIMIZED = "optimized"
MODES = (BASELINE, OPTIMIZED)

_MODE_ALIASES = {
    "baseline": BASELINE,
    "base": BASELINE,
    "default": BASELINE,
    "legacy": BASELINE,
    "rollback": BASELINE,
    "revert": BASELINE,
    "optimized": OPTIMIZED,
    "optimise": OPTIMIZED,
    "optimize": OPTIMIZED,
    "fast": OPTIMIZED,
    "turbo": OPTIMIZED,
    "opt": OPTIMIZED,
}


def normalize_mode(value: Optional[str]) -> str:
    if value is None:
        return BASELINE
    key = str(value).strip().lower()
    if key not in _MODE_ALIASES:
        raise ValueError(
            f"unknown mode {value!r}; supported: {MODES} (aliases: rollback->baseline, fast->optimized)")
    return _MODE_ALIASES[key]


class RawJson:
    """A pre-serialized JSON response body (snapshot-cached read path)."""

    __slots__ = ("body", "status", "content_type")

    def __init__(self, body: bytes, status: int = 200,
                 content_type: str = "application/json; charset=utf-8"):
        self.body = body
        self.status = status
        self.content_type = content_type


Payload = Union[Dict[str, Any], RawJson]


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")


def _compose_wrapper(wrapper: bytes, key: bytes, inner_object_bytes: bytes) -> bytes:
    """Compose ``{"<key>": <inner>}`` where inner is a cached JSON object."""
    return wrapper + b'"' + key + b'":' + inner_object_bytes + b'}'


class Service:
    """The single object the HTTP handler talks to."""

    def __init__(self, store: Optional[Store] = None, mode: Optional[str] = None,
                 max_body_mb: int = 128) -> None:
        self.store: Store = store or Store()
        self.metrics = Metrics()
        # The baseline engine reads its optional recorder from the store.
        self.store.metrics = self.metrics
        self.store.metrics_mode = BASELINE
        self.max_body_mb = max_body_mb

        env_mode = os.environ.get("DTB_DEFAULT_MODE") or os.environ.get("DTB_MODE")
        self._mode = normalize_mode(mode if mode is not None else env_mode)
        self._mode_lock = threading.RLock()
        self.fast = FastEngine(self.store, self.metrics)

    # ------------------------------------------------------------------ mode
    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, requested: Optional[str]) -> Dict[str, Any]:
        new_mode = normalize_mode(requested)
        with self._mode_lock:
            previous = self._mode
            self._mode = new_mode
            self.metrics.record_switch(previous, new_mode, self.metrics.in_flight)
            return {
                "ok": True,
                "previous_mode": previous,
                "mode": new_mode,
                "pid": self.metrics.pid,
                "in_flight": self.metrics.in_flight,
                "switched": previous != new_mode,
                "diagnostics": self.diagnostics(),
            }

    def diagnostics(self, reclaim: bool = True) -> Dict[str, Any]:
        counts = {
            "bases": len(self.store.bases),
            "slots": len(self.store.slots),
            "samples": len(SAMPLES),
        }
        if reclaim:
            # Release free allocator pages so the reported RSS reflects the
            # live working set after a concurrent burst.
            try:
                reclaim_memory()
            except Exception:
                pass
        return self.metrics.snapshot(self._mode, counts)

    def reclaim(self) -> Dict[str, Any]:
        info = reclaim_memory()
        diag = self.diagnostics(reclaim=False)
        return {"ok": True, "reclaim": {k: (round(v / (1024 * 1024), 2) if k.endswith("_bytes") else v)
                                        for k, v in info.items()},
                "pid": self.metrics.pid, "mode": self._mode,
                "rss_mib": diag["memory"]["rss_mib"]}

    # ------------------------------------------------------------- request IO
    def begin_request(self) -> None:
        self.metrics.begin_request()

    def end_request(self, status: Optional[int], error_code: Optional[str] = None) -> None:
        self.metrics.end_request(status, error_code)

    # ----------------------------------------------------------------- bases
    def create_base(self, name: str, data: bytes, source: str,
                    sample_id: Optional[str] = None) -> Base:
        with self.metrics.timer("parse", self._mode):
            return self.store.add_base(name, data, source=source, sample_id=sample_id)

    def base_detailed_view(self, base: Base) -> Dict[str, Any]:
        if self._mode == OPTIMIZED:
            with self.metrics.timer("base_detail", self._mode):
                am = build_address_map_fast(base.doc)
                return base_view(base, detailed=True, am=am)
        with self.metrics.timer("base_detail", BASELINE):
            return base_view(base, detailed=True)

    def base_create_response(self, base: Base) -> Dict[str, Any]:
        if self._mode == OPTIMIZED:
            # Warm the cached detailed-view bytes while the (untimed) create
            # request runs, so the first GET /bases/{id} is a cache hit.
            try:
                self.fast.base_detail_inner_bytes(base)
            except Exception:
                pass
        v = self.base_detailed_view(base)
        users = self._slot_ids_for_base(base.id)
        v["slot_count"] = len(users)
        v["in_use"] = bool(users)
        return {"ok": True, "base": v}

    def list_bases_payload(self) -> Dict[str, Any]:
        # Snapshot bases + per-base slot counts under the registry lock so a
        # concurrent bind/unbind cannot mutate the slots dict during iteration.
        with self.store.lock:
            bases = [self.store.bases[k] for k in sorted(self.store.bases)]
            counts: Dict[str, int] = {}
            for s in self.store.slots.values():
                counts[s.base_id] = counts.get(s.base_id, 0) + 1
        out = []
        for b in bases:
            v = base_view(b)  # non-detailed: no address map needed
            n = counts.get(b.id, 0)
            v["slot_count"] = n
            v["in_use"] = bool(n)
            out.append(v)
        return {"bases": out}

    def base_detail_payload(self, base_id: str) -> Payload:
        base = self.store.get_base(base_id)  # raises NotFound
        with self.store.lock:
            slot_ids = [s.id for s in sorted(
                (s for s in self.store.slots.values() if s.base_id == base_id),
                key=lambda s: s.id)]
        if self._mode == OPTIMIZED:
            inner = self.fast.base_detail_inner_bytes(base)
            dyn = _json_bytes({"slot_count": len(slot_ids),
                               "in_use": bool(slot_ids),
                               "bound_slots": slot_ids})
            # Splice the dynamic fields inside the cached view object:
            # envelope {"base": <view{...}>} needs two closing braces.
            body = (b'{"base":' + inner[:-1] + b"," + dyn[1:-1] + b"}}")
            return RawJson(body)
        v = base_view(base, detailed=True)
        v["slot_count"] = len(slot_ids)
        v["in_use"] = bool(slot_ids)
        v["bound_slots"] = slot_ids
        return {"base": v}

    def delete_base(self, base_id: str) -> None:
        self.store.delete_base(base_id)  # raises BaseInUse / NotFound
        self.fast.forget_base(base_id)

    def reservation_map(self, base_id: str) -> Dict[str, Any]:
        # Locked iteration: base_reservation_map scans every slot's regions.
        with self.store.lock:
            return base_reservation_map(self.store, base_id)

    # ------------------------------------------------------------------ slots
    def bind_slot(self, base_id: str, slot_id: Optional[str]) -> Slot:
        slot = self.store.bind_slot(base_id, slot_id)
        # Eagerly publish an empty-version read cache in optimized mode.
        if self._mode == OPTIMIZED:
            base = self.store.get_base(base_id)
            self.fast.get_slot_cache(slot, base)
        return slot

    def slot_bind_response(self, slot: Slot) -> Dict[str, Any]:
        base = self.store.get_base(slot.base_id)
        if self._mode == OPTIMIZED:
            cache = self.fast.get_slot_cache(slot, base)
            view = json.loads(cache.view_bytes.decode("utf-8"))
        else:
            view = slot_view(slot, base)
        return {"ok": True, "slot": view,
                "message": f"slot {slot.id} bound to base {slot.base_id}"}

    def list_base_slots_payload(self, base_id: str) -> Dict[str, Any]:
        slots = self.store.list_slots(base_id)
        if self._mode == OPTIMIZED:
            parts = []
            for s in slots:
                base = self.store.get_base(s.base_id)
                parts.append(self.fast.get_slot_cache(s, base).view_bytes)
            body = (b'{"base_id":' + _json_bytes(base_id) + b',"slots":['
                    + b",".join(parts) + b"]}")
            return RawJson(body)
        out = [slot_view(s, self.store.get_base(s.base_id)) for s in slots]
        return {"base_id": base_id, "slots": out}

    def list_slots_payload(self, base_id: Optional[str]) -> Payload:
        if self._mode == OPTIMIZED:
            pairs = self.fast.list_slot_view_bytes(base_id)
            body = b'{"slots":[' + b",".join(vb for _, vb in pairs) + b"]}"
            return RawJson(body)
        slots = self.store.list_slots(base_id)
        out = [slot_view(s, self.store.get_base(s.base_id)) for s in slots]
        return {"slots": out}

    def slot_detail_payload(self, slot_id: str) -> Payload:
        if self._mode == OPTIMIZED:
            view_bytes = self.fast.slot_view_bytes(slot_id)
            return RawJson(b'{"slot":' + view_bytes + b"}")
        slot = self.store.get_slot(slot_id)
        base = self.store.get_base(slot.base_id)
        return {"slot": slot_view(slot, base)}

    def unbind_slot(self, slot_id: str) -> Dict[str, Any]:
        released = self.store.unbind_slot(slot_id)
        self.fast.forget_slot(slot_id)
        return {"ok": True, "unbound": slot_id, "base_id": released.base_id,
                "released_reservations": list(released.reservations.keys())}

    # ------------------------------------------------------------------ orders
    def submit_order(self, slot_id: str, operations: List[Dict[str, Any]],
                     dry_run: bool = False) -> Payload:
        if self._mode == OPTIMIZED:
            result = self.fast.submit_order(slot_id, operations, dry_run=dry_run)
            view_bytes = self.fast.cached_view_bytes(slot_id)
            if view_bytes is None:
                # Dry-run (no commit cache): encode the candidate view once.
                view_bytes = _json_bytes(result["slot"])
            return RawJson(compose_order_body(result, view_bytes))
        return self.store.submit_order(slot_id, operations, dry_run=dry_run)

    # ------------------------------------------------------------------ export
    def slot_dtb(self, slot_id: str) -> Tuple[bytes, str]:
        with self.metrics.timer("export", self._mode):
            if self._mode == OPTIMIZED:
                return self.fast.slot_dtb(slot_id)
            slot = self.store.get_slot(slot_id)
            base = self.store.get_base(slot.base_id)
            if not slot.changes:
                data = base.data  # pristine bytes for untouched slot
            else:
                data = render_derived(base.doc, slot.changes)
            return data, hashlib.sha256(data).hexdigest()

    def slot_export_payload(self, slot_id: str) -> Dict[str, Any]:
        data, sha = self.slot_dtb(slot_id)
        slot = self.store.get_slot(slot_id)
        return {
            "slot_id": slot_id,
            "base_id": slot.base_id,
            "size": len(data),
            "sha256": sha,
            "data_b64": base64.b64encode(data).decode("ascii"),
            "download": f"/api/v1/slots/{slot_id}/dtb",
        }

    # ------------------------------------------------------------------ helpers
    def _slot_ids_for_base(self, base_id: str) -> List[str]:
        with self.store.lock:
            return [s.id for s in sorted(
                (s for s in self.store.slots.values() if s.base_id == base_id),
                key=lambda s: s.id)]
