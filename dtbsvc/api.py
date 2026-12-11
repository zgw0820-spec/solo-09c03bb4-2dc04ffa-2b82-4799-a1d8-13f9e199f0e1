"""HTTP API for the DTB verification & slot-derivation service.

The router exposes the canonical ``/api/v1/...`` surface and the same
routes without the prefix (e.g. ``/bases``) for convenience.  All responses
are JSON except ``.../dtb`` downloads and the bundled web console.

The handler talks to a :class:`dtbsvc.runtime.Service` facade which dispatches
to either the original ``baseline`` engine or the optimized engine and owns
the read-only diagnostics / hot mode-switch API.
"""

from __future__ import annotations

import json
import re
import traceback
from http import HTTPStatus
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import SERVICE_NAME, __version__
from .dtbformat import describe_value
from .dtbparse import parse_document, read_u32
from .samples import get_sample, list_samples, sample_bytes, sample_catalog
from .engine import (
    BaseInUse,
    NotFound,
    OrderRejected,
    Store,
    ValidationRejected,
)
from .runtime import RawJson, Service

WEB_INDEX = Path(__file__).parent / "web" / "index.html"
MAX_BODY_DEFAULT_MB = 128


# ---------------------------------------------------------------------------
# Report helpers
# ---------------------------------------------------------------------------


def validation_report(data: bytes) -> Dict[str, Any]:
    doc = parse_document(data)
    total_props = sum(len(n.props) for n in doc.nodes)
    phandles: Dict[str, int] = {}
    for n in doc.nodes:
        for p in n.props:
            if p.name == "phandle" and p.length == 4:
                phandles[n.path] = read_u32(p.value, 0)
    return {
        "ok": doc.ok,
        "error_count": len(doc.errors),
        "warning_count": len([d for d in doc.diagnostics if d.severity == "warning"]),
        "errors": [d.to_dict() for d in doc.errors],
        "warnings": [d.to_dict() for d in doc.diagnostics if d.severity == "warning"],
        "summary": {
            "size": len(data),
            "header": doc.header.as_dict() if doc.header else None,
            "node_count": len(doc.nodes),
            "property_count": total_props,
            "phandle_count": len(phandles),
            "phandles": phandles,
            "mem_reservation_count": len(doc.mem_reservations),
        },
    }


CATALOG: Dict[str, Any] = {
    "service": SERVICE_NAME,
    "version": __version__,
    "description": (
        "v17 Flattened Device Tree verification and chassis-slot derivation API. "
        "Validate headers/three blocks/alignment/bounds/overlap, node closure, "
        "sibling/property name uniqueness and phandle validity/uniqueness; "
        "create bases from built-in samples (including the 16-bus x 128-peripheral "
        "scale sample) or uploads; bind slots and submit atomic property/status/"
        "reservation orders with cross-slot conflict arbitration; export "
        "byte-preserving derived .dtb files.  The /diagnostics API reports PID, "
        "engine mode (baseline default / optimized), in-flight and error counts "
        "and parse/arbitration/export timings; POST /diagnostics/mode hot-switches "
        "the engine without restarting."
    ),
    "api_prefix": "/api/v1 (routes also work without the prefix)",
    "endpoints": [
        {"method": "GET", "path": "/healthz", "purpose": "liveness probe"},
        {"method": "GET", "path": "/", "purpose": "this catalog"},
        {"method": "GET", "path": "/openapi.json", "purpose": "minimal OpenAPI description"},
        {"method": "GET", "path": "/ui", "purpose": "browser console"},
        {"method": "GET", "path": "/diagnostics", "purpose": "read-only runtime diagnostics: pid, mode, in-flight, error counts, parse/arbitration/export latencies"},
        {"method": "POST", "path": "/diagnostics/mode", "purpose": "hot-switch engine mode {\"mode\":\"baseline|optimized\"} (alias rollback=baseline); PID unchanged, state preserved"},
        {"method": "POST", "path": "/diagnostics/reclaim", "purpose": "best-effort GC + malloc_trim to return free heap pages (memory hygiene)"},
        {"method": "GET", "path": "/api/v1/samples", "purpose": "list built-in samples (valid scale samples + 5 bad)"},
        {"method": "GET", "path": "/api/v1/samples/{id}", "purpose": "sample metadata"},
        {"method": "GET", "path": "/api/v1/samples/{id}/dtb", "purpose": "download sample .dtb"},
        {"method": "GET", "path": "/api/v1/samples/{id}/report", "purpose": "validate a sample, return offset-bearing diagnostics"},
        {"method": "POST", "path": "/api/v1/validate", "purpose": "stateless validation (raw octet-stream, JSON sample_id/data_b64/data_hex, or multipart file)"},
        {"method": "POST", "path": "/api/v1/bases", "purpose": "create base from sample_id / upload (multipart file or raw bytes or JSON)"},
        {"method": "GET", "path": "/api/v1/bases", "purpose": "list bases"},
        {"method": "GET", "path": "/api/v1/bases/{id}", "purpose": "base detail: header, blocks, tree, address map, phandles"},
        {"method": "DELETE", "path": "/api/v1/bases/{id}", "purpose": "delete base (409 while slots are bound)"},
        {"method": "GET", "path": "/api/v1/bases/{id}/dtb", "purpose": "download pristine base bytes"},
        {"method": "GET", "path": "/api/v1/bases/{id}/reservations", "purpose": "cross-slot reservation map and conflicts"},
        {"method": "POST", "path": "/api/v1/bases/{id}/slots", "purpose": "bind a new slot to the base (optional {\"slot_id\"})"},
        {"method": "GET", "path": "/api/v1/bases/{id}/slots", "purpose": "list slots bound to a base with full views"},
        {"method": "GET", "path": "/api/v1/slots", "purpose": "list slots (?base_id=...)"},
        {"method": "POST", "path": "/api/v1/slots", "purpose": "flat bind alias {\"base_id\":...,\"slot_id\":...}"},
        {"method": "GET", "path": "/api/v1/slots/{id}", "purpose": "slot detail with changes, reservations and effective address map (single committed version)"},
        {"method": "DELETE", "path": "/api/v1/slots/{id}", "purpose": "unbind slot and release its reservations"},
        {"method": "POST", "path": "/api/v1/slots/{id}/orders", "purpose": "atomically apply operations (set_property/set_status/remove_property/put_reservation/remove_reservation/reset)"},
        {"method": "POST", "path": "/api/v1/slots/{id}/dry-run", "purpose": "validate an order without committing"},
        {"method": "GET", "path": "/api/v1/slots/{id}/dtb", "purpose": "export the slot-derived legal v17 .dtb (one committed version)"},
        {"method": "GET", "path": "/api/v1/slots/{id}/export", "purpose": "export as JSON {data_b64, sha256, size}"},
    ],
    "modes": {
        "baseline": "original straightforward engine; default; kept as the performance/correctness reference",
        "optimized": "snapshot-cached reads, sweep-line address map and lock-free immutable view payloads; identical diagnostics offsets and exported bytes",
        "switch": "POST /api/v1/diagnostics/mode {\"mode\":\"optimized\"} or {\"mode\":\"baseline\"} (\"rollback\" alias)",
    },
    "order_operation_example": {
        "operations": [
            {"op": "set_status", "node": "/soc@10000000/i2c@10030000", "status": "okay"},
            {"op": "set_property", "node": "/", "name": "chassis-policy", "value": {"type": "string", "value": "dual-slot"}},
            {"op": "put_reservation", "name": "dma-pool", "mode": "shared", "start": 0x82000000, "size": 0x01000000},
        ]
    },
    "rules": [
        "Validation diagnostics include absolute byte offset + reason; a failed base/order mutates nothing.",
        "reg intervals decode with the parent's #address-cells/#size-cells (1 or 2 cells; defaults 1/1); positive size and no overflow required.",
        "A node is enabled iff its own and every ancestor's status is not exactly 'disabled' (absent status means enabled).",
        "Same-named shared regions across slots on one base must have identical intervals; different-named or exclusive regions must be pairwise disjoint.",
        "Slot reservations must lie inside an enabled /memory reg and must not overlap any other enabled node reg.",
        "Any conflict rejects the whole order (atomic); cross-slot arbitration is serialized so concurrent conflicts commit zero overlapping regions.",
        "Bases with bound slots cannot be deleted.",
        "Export preserves untouched items' original order and bytes; unchanged slots export the pristine base blob. Both engine modes emit byte-identical .dtb.",
    ],
}


def openapi_document() -> Dict[str, Any]:
    paths: Dict[str, Any] = {}
    for ep in CATALOG["endpoints"]:
        p = ep["path"].replace("/api/v1", "")
        if p == "/":
            continue
        paths.setdefault(p, {})[ep["method"].lower()] = {
            "summary": ep["purpose"],
            "responses": {"200": {"description": "OK"}, "4xx": {"description": "error JSON with code/reason/offset"}},
        }
    return {
        "openapi": "3.0.3",
        "info": {"title": SERVICE_NAME, "version": __version__,
                 "description": CATALOG["description"]},
        "servers": [{"url": "/api/v1"}, {"url": "/"}],
        "paths": paths,
    }


# ---------------------------------------------------------------------------
# Multipart parsing (minimal, stdlib only)
# ---------------------------------------------------------------------------


def parse_multipart(body: bytes, content_type: str) -> Dict[str, Dict[str, Any]]:
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type)
    if not m:
        raise ValueError("multipart Content-Type missing boundary")
    boundary = b"--" + (m.group(1) or m.group(2)).strip().encode()
    parts = body.split(boundary)
    fields: Dict[str, Dict[str, Any]] = {}
    for part in parts:
        if not part or part in (b"--", b"--\r\n", b"\r\n", b"--\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        header_blob, sep, content = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers: Dict[str, str] = {}
        for line in header_blob.decode("utf-8", "replace").split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        cd = headers.get("content-disposition", "")
        name_m = re.search(r'name="([^"]*)"', cd)
        file_m = re.search(r'filename="([^"]*)"', cd)
        if not name_m:
            continue
        name = name_m.group(1)
        fields[name] = {
            "headers": headers,
            "data": content,
            "filename": file_m.group(1) if file_m else None,
        }
    return fields


def decode_json_payload(payload: Dict[str, Any]) -> Optional[bytes]:
    """Extract DTB bytes from a JSON control payload."""
    if "data_b64" in payload and payload["data_b64"] is not None:
        import base64
        return base64.b64decode(payload["data_b64"])
    if "data_hex" in payload and payload["data_hex"] is not None:
        return bytes.fromhex(str(payload["data_hex"]).replace(" ", "").replace("0x", ""))
    if "data" in payload and isinstance(payload["data"], list):
        return bytes(int(x) & 0xFF for x in payload["data"])
    if "content_b64" in payload:
        import base64
        return base64.b64decode(payload["content_b64"])
    return None


# ---------------------------------------------------------------------------
# Handler factory
# ---------------------------------------------------------------------------


def make_handler(service: Any = None, max_body_mb: int = MAX_BODY_DEFAULT_MB) -> type:
    # Backwards compatibility: make_handler(Store()) still works and runs the
    # original baseline engine wrapped in a Service with diagnostics.
    if isinstance(service, Service):
        svc = service
    elif isinstance(service, Store):
        svc = Service(store=service, mode="baseline", max_body_mb=max_body_mb)
    else:
        svc = Service(mode="baseline", max_body_mb=max_body_mb)
    web_index_bytes = WEB_INDEX.read_bytes() if WEB_INDEX.exists() else b""

    class Handler(BaseHTTPRequestHandler):
        server_version = f"{SERVICE_NAME}/{__version__}"
        protocol_version = "HTTP/1.1"

        # --- quiet-ish logging -------------------------------------------------
        def log_message(self, fmt: str, *args: Any) -> None:
            try:
                print(f"[http] {self.address_string()} {fmt % args}", flush=True)
            except Exception:
                pass

        # --- response helpers --------------------------------------------------
        def send_response(self, code: int, message: Optional[str] = None) -> None:  # noqa: N802
            self._sent_status = code
            super().send_response(code, message)

        def _common_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,PUT,OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type,Authorization,X-Base-Name,X-Slot-Id")
            self.send_header("Access-Control-Max-Age", "600")

        def send_json(self, status: int, obj: Any) -> None:
            body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._common_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json_bytes(self, status: int, body: bytes,
                            content_type: str = "application/json; charset=utf-8") -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._common_headers()
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_payload(self, status: int, payload: Any) -> None:
            if isinstance(payload, RawJson):
                self.send_json_bytes(payload.status or status, payload.body, payload.content_type)
            else:
                self.send_json(status, payload)

        def send_bytes(self, status: int, data: bytes, content_type: str = "application/octet-stream",
                        filename: Optional[str] = None, extra_headers: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if filename:
                safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", filename)
                self.send_header("Content-Disposition", f'attachment; filename="{safe}"')
            self._common_headers()
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def send_error_json(self, status: int, code: str, message: str,
                             errors: Optional[List[Dict[str, Any]]] = None,
                             extra: Optional[Dict[str, Any]] = None) -> None:
            self._error_code = code
            payload: Dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
            if errors is not None:
                payload["errors"] = errors
            if extra:
                payload.update(extra)
            self.send_json(status, payload)

        # --- body reading ------------------------------------------------------
        def read_body(self) -> bytes:
            clen = self.headers.get("Content-Length")
            if clen is None:
                return b""
            try:
                length = int(clen)
            except ValueError:
                raise ValueError("invalid Content-Length")
            if length < 0:
                raise ValueError("invalid Content-Length")
            if length > svc.max_body_mb * 1024 * 1024:
                raise _BodyTooLarge(length, svc.max_body_mb * 1024 * 1024)
            return self.rfile.read(length)

        def read_json(self) -> Dict[str, Any]:
            body = self.read_body()
            if not body:
                return {}
            try:
                obj = json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(f"request body is not valid JSON: {exc}") from exc
            if not isinstance(obj, dict):
                raise ValueError("JSON request body must be an object")
            return obj

        def read_json_any(self) -> Any:
            """Like read_json but accepts a top-level list (e.g. a bare order)."""
            body = self.read_body()
            if not body:
                return {}
            try:
                return json.loads(body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError(f"request body is not valid JSON: {exc}") from exc

        @staticmethod
        def _ops_from_payload(payload: Any) -> Optional[List[Dict[str, Any]]]:
            if isinstance(payload, list):
                return payload
            if isinstance(payload, dict):
                ops = payload.get("operations") or payload.get("ops")
                if isinstance(ops, list):
                    return ops
            return None

        # --- routing -----------------------------------------------------------
        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self._common_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._dispatch("DELETE")

        def _route_path(self) -> str:
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/v1"):
                path = path[len("/api/v1"):] or "/"
            elif path.startswith("/api/"):
                path = path[len("/api"):] or "/"
            return path

        def _query(self) -> Dict[str, str]:
            q = parse_qs(urlparse(self.path).query)
            return {k: v[0] for k, v in q.items()}

        def _dispatch(self, method: str) -> None:
            self._sent_status = 200
            self._error_code: Optional[str] = None
            svc.begin_request()
            try:
                path = self._route_path()
                q = self._query()
                self._route(method, path, q)
            except _BodyTooLarge as exc:
                self.send_error_json(413, "payload_too_large",
                                     f"request body {exc.length} bytes exceeds limit {exc.limit}")
            except ValueError as exc:
                self.send_error_json(400, "bad_request", str(exc))
            except NotFound as exc:
                self.send_error_json(404, "not_found", str(exc))
            except BaseInUse as exc:
                self.send_error_json(409, "base_in_use", str(exc),
                                     extra={"base_id": exc.base_id, "slot_ids": exc.slot_ids})
            except ValidationRejected as exc:
                self.send_error_json(422, "dtb_validation_failed",
                                     "DTB validation failed; no base was created and state is unchanged",
                                     errors=exc.errors)
            except OrderRejected as exc:
                self.send_error_json(422, "order_rejected",
                                     "order rejected as a whole; slot state is unchanged",
                                     errors=exc.errors)
            except (ConnectionError, BrokenPipeError, ConnectionResetError):
                # Client went away (common under aggressive concurrency); nothing to reply to.
                self._error_code = "client_disconnected"
            except Exception as exc:  # pragma: no cover - defensive last resort
                traceback.print_exc()
                try:
                    self.send_error_json(500, "internal_error", f"{type(exc).__name__}: {exc}")
                except Exception:
                    pass
            finally:
                try:
                    svc.end_request(getattr(self, "_sent_status", 500),
                                    getattr(self, "_error_code", None))
                except Exception:
                    pass

        # --- route table -------------------------------------------------------
        def _route(self, method: str, path: str, q: Dict[str, str]) -> None:
            # Top-level informational routes
            if path == "/" and method == "GET":
                return self.send_json(200, CATALOG)
            if path in ("/healthz", "/health") and method == "GET":
                return self.send_json(200, {"status": "ok", "service": SERVICE_NAME,
                                            "version": __version__, "pid": svc.metrics.pid,
                                            "mode": svc.mode})
            if path == "/openapi.json" and method == "GET":
                return self.send_json(200, openapi_document())
            if path in ("/ui", "/ui/", "/ui/index.html") and method == "GET":
                if web_index_bytes:
                    return self.send_bytes(200, web_index_bytes, "text/html; charset=utf-8")
                return self.send_error_json(404, "not_found", "web console not bundled")

            # Read-only diagnostics + hot mode switch
            if path in ("/diagnostics", "/diagnostics/", "/admin/diagnostics") and method == "GET":
                return self.send_json(200, svc.diagnostics())
            if path in ("/diagnostics/reclaim", "/admin/reclaim") and method in ("POST", "GET"):
                return self.send_json(200, svc.reclaim())
            if path in ("/diagnostics/mode", "/mode", "/admin/mode") and method in ("POST", "PUT"):
                payload = self.read_json()
                requested = payload.get("mode") or payload.get("target") or payload.get("to")
                try:
                    result = svc.set_mode(str(requested) if requested is not None else None)
                except ValueError as exc:
                    return self.send_error_json(400, "bad_mode", str(exc))
                return self.send_json(200, result)

            # Samples
            if path == "/samples" and method == "GET":
                return self.send_json(200, {"samples": sample_catalog()})
            m = re.fullmatch(r"/samples/([A-Za-z0-9_.-]+)(/(dtb|report))?", path)
            if m and method == "GET":
                sid, suffix = m.group(1), m.group(3)
                sample = get_sample(sid)
                if sample is None:
                    raise NotFound("sample", sid)
                if suffix == "dtb":
                    return self.send_bytes(200, sample.bytes(), "application/octet-stream",
                                           filename=f"{sample.id}.dtb")
                data = sample.bytes()
                if suffix == "report":
                    with svc.metrics.timer("validate", svc.mode):
                        report = validation_report(data)
                    return self.send_json(200, {"sample_id": sid, **report})
                detail = {
                    "id": sample.id, "title": sample.title, "category": sample.category,
                    "description": sample.description, "expected_codes": sample.expected_codes,
                    "size": len(sample.bytes()),
                    "endpoints": {"dtb": f"/api/v1/samples/{sid}/dtb",
                                  "report": f"/api/v1/samples/{sid}/report"},
                }
                if sample.spec is not None:
                    detail["spec"] = sample.spec
                return self.send_json(200, detail)

            # Stateless validation (plus common aliases)
            if path in ("/validate", "/verify", "/dtb/validate") and method == "POST":
                return self._handle_validate()

            # Bases collection
            if path == "/bases" and method == "GET":
                return self.send_payload(200, svc.list_bases_payload())
            if path == "/bases" and method == "POST":
                return self._create_base()

            # Base item routes
            m = re.fullmatch(r"/bases/([A-Za-z0-9_.-]+)(/(dtb|reservations|slots))?", path)
            if m:
                bid, suffix = m.group(1), m.group(3)
                if suffix is None and method == "GET":
                    return self.send_payload(200, svc.base_detail_payload(bid))
                if suffix is None and method == "DELETE":
                    svc.delete_base(bid)
                    return self.send_json(200, {"ok": True, "deleted": bid})
                if suffix == "dtb" and method == "GET":
                    base = svc.store.get_base(bid)  # raises 404
                    return self.send_bytes(200, base.data, "application/octet-stream",
                                           filename=f"{base.id}.dtb")
                if suffix == "reservations" and method == "GET":
                    return self.send_json(200, svc.reservation_map(bid))
                if suffix == "slots" and method == "GET":
                    return self.send_payload(200, svc.list_base_slots_payload(bid))
                if suffix == "slots" and method == "POST":
                    payload = self._optional_json()
                    sid = payload.get("slot_id") or payload.get("id")
                    try:
                        slot = svc.bind_slot(bid, str(sid) if sid else None)
                    except ValueError as exc:
                        return self.send_error_json(400, "bad_slot_id", str(exc))
                    return self.send_json(201, svc.slot_bind_response(slot))

            # Slots collection
            if path == "/slots" and method == "GET":
                bid = q.get("base_id")
                return self.send_payload(200, svc.list_slots_payload(bid))
            if path == "/slots" and method == "POST":
                # Flat binding alias: {"base_id": "<id>", "slot_id": optional}
                payload = self.read_json()
                bid = payload.get("base_id") or payload.get("base")
                if not bid:
                    return self.send_error_json(400, "bad_request",
                                                "POST /slots requires {'base_id': '<base id>'}")
                sid = payload.get("slot_id") or payload.get("id")
                try:
                    slot = svc.bind_slot(str(bid), str(sid) if sid else None)
                except ValueError as exc:
                    return self.send_error_json(400, "bad_slot_id", str(exc))
                return self.send_json(201, svc.slot_bind_response(slot))

            # Slot item routes
            m = re.fullmatch(r"/slots/([A-Za-z0-9_.-]+)(/(orders|dry-run|dtb|export))?", path)
            if m:
                sid, suffix = m.group(1), m.group(3)
                if suffix is None and method == "GET":
                    return self.send_payload(200, svc.slot_detail_payload(sid))
                if suffix is None and method == "DELETE":
                    return self.send_json(200, svc.unbind_slot(sid))
                if suffix == "orders" and method == "POST":
                    payload = self.read_json_any()
                    ops = self._ops_from_payload(payload)
                    result = svc.submit_order(sid, ops if ops is not None else [], dry_run=False)
                    return self.send_payload(200, result)
                if suffix == "dry-run" and method == "POST":
                    payload = self.read_json_any()
                    ops = self._ops_from_payload(payload)
                    result = svc.submit_order(sid, ops if ops is not None else [], dry_run=True)
                    return self.send_payload(200, result)
                if suffix == "dtb" and method == "GET":
                    data, sha = svc.slot_dtb(sid)
                    return self.send_bytes(200, data, "application/octet-stream",
                                           filename=f"{sid}-derived.dtb",
                                           extra_headers={"X-DTB-Sha256": sha})
                if suffix == "export" and method == "GET":
                    return self.send_json(200, svc.slot_export_payload(sid))

            return self.send_error_json(404, "route_not_found", f"no route for {method} {path}",
                                         extra={"catalog": "/", "openapi": "/openapi.json"})

        # --- payload extraction ------------------------------------------------
        def _handle_validate(self) -> None:
            data = self._extract_upload_bytes(allow_sample=True)
            if data is None:
                return self.send_error_json(
                    400, "bad_request",
                    "provide raw DTB bytes (application/octet-stream), a multipart 'file', "
                    "or JSON {'sample_id': ...} / {'data_b64': ...} / {'data_hex': ...}")
            with svc.metrics.timer("validate", svc.mode):
                report = validation_report(data)
            return self.send_json(200, report)

        def _optional_json(self) -> Dict[str, Any]:
            ctype = self.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return self.read_json()
            body = self.read_body()
            if not body:
                return {}
            try:
                obj = json.loads(body.decode("utf-8"))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}

        def _extract_upload_bytes(self, allow_sample: bool = True) -> Optional[bytes]:
            ctype = self.headers.get("Content-Type", "") or ""
            if "multipart/form-data" in ctype:
                body = self.read_body()
                fields = parse_multipart(body, ctype)
                if "file" in fields:
                    return fields["file"]["data"]
                for key in ("dtb", "blob", "data"):
                    if key in fields:
                        return fields[key]["data"]
                # maybe sample_id field only
                if "sample_id" in fields:
                    sid = fields["sample_id"]["data"].decode("utf-8").strip()
                    s = get_sample(sid)
                    if s:
                        return s.bytes()
                return None
            if "application/json" in ctype:
                payload = self.read_json()
                if allow_sample and payload.get("sample_id"):
                    s = get_sample(str(payload["sample_id"]))
                    if s is None:
                        raise NotFound("sample", str(payload["sample_id"]))
                    return s.bytes()
                data = decode_json_payload(payload)
                if data is not None:
                    return data
                # JSON may itself be the raw... no
                return None
            # Raw binary (octet-stream or unknown)
            body = self.read_body()
            return body if body else None

        def _create_base(self) -> None:
            ctype = self.headers.get("Content-Type", "") or ""
            name = self._query().get("name") or self.headers.get("X-Base-Name")
            sample_id: Optional[str] = None
            data: Optional[bytes] = None
            source = "upload"

            if "multipart/form-data" in ctype:
                body = self.read_body()
                fields = parse_multipart(body, ctype)
                if "file" in fields:
                    data = fields["file"]["data"]
                    fname = fields["file"].get("filename")
                    if not name and fname:
                        name = re.sub(r"\.dtb$", "", fname, flags=re.I)
                if "name" in fields:
                    name = fields["name"]["data"].decode("utf-8").strip() or name
                if "sample_id" in fields:
                    sample_id = fields["sample_id"]["data"].decode("utf-8").strip()
                if data is None and sample_id:
                    s = get_sample(sample_id)
                    if s is None:
                        raise NotFound("sample", sample_id)
                    data = s.bytes()
                    source = f"sample:{sample_id}"
            elif "application/json" in ctype:
                payload = self.read_json()
                name = name or payload.get("name")
                if payload.get("sample_id"):
                    sample_id = str(payload["sample_id"])
                    s = get_sample(sample_id)
                    if s is None:
                        raise NotFound("sample", sample_id)
                    data = s.bytes()
                    source = f"sample:{sample_id}"
                else:
                    data = decode_json_payload(payload)
                    if data is None and payload.get("data") is None:
                        raise ValueError("JSON body requires 'sample_id' or 'data_b64'/'data_hex'/'data'")
                    source = "upload-json"
            else:
                data = self.read_body()
                if not data:
                    raise ValueError("empty request body; upload a .dtb or choose a sample")
                source = "upload-raw"

            if data is None:
                raise ValueError("could not read DTB bytes from request")
            if not name:
                name = sample_id or f"upload-{len(data)}B"
            base = svc.create_base(str(name), data, source=source, sample_id=sample_id)
            self.send_json(201, svc.base_create_response(base))

    return Handler


class _BodyTooLarge(Exception):
    def __init__(self, length: int, limit: int):
        self.length, self.limit = length, limit
        super().__init__(f"body {length} > {limit}")


class DtbHTTPServer(ThreadingHTTPServer):
    """Threaded server with a burst-friendly listen backlog.

    The stdlib default backlog is 5, which is too small for a 32-slot
    simultaneous order burst; a larger queue avoids transport resets when
    many clients connect at once.  Client disconnects under load are normal
    and are not server errors.
    """

    request_queue_size = 256
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
                            TimeoutError)):
            return
        super().handle_error(request, client_address)


def create_server(host: str = "0.0.0.0", port: int = 8000,
                  store: Optional[Store] = None, max_body_mb: int = MAX_BODY_DEFAULT_MB,
                  mode: Optional[str] = None) -> DtbHTTPServer:
    if isinstance(store, Service):
        svc = store
        if mode is not None:
            svc.set_mode(mode)
    else:
        svc = Service(store=store, mode=mode, max_body_mb=max_body_mb)
    handler = make_handler(svc, max_body_mb)
    httpd = DtbHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    httpd.store = svc.store  # type: ignore[attr-defined]
    httpd.service = svc  # type: ignore[attr-defined]
    return httpd
