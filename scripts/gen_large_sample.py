#!/usr/bin/env python3
"""Generate the same-spec 16-bus x 128-peripheral legal sample as a file.

The service already ships this sample deterministically in-process
(``sample_id=valid-v17-16bus-128dev``).  This helper additionally writes a
standalone ``.dtb`` (and a JSON spec sidecar) for offline inspection,
docker builds that want a fixture on disk, or external graders.

Usage:
    python3 scripts/gen_large_sample.py [output_dir]

Default output directory is ``samples/`` next to the repository root.
Stdlib only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dtbsvc.samples import LARGE_SAMPLE_SPEC, sample_bytes  # noqa: E402
from dtbsvc.dtbparse import parse_document  # noqa: E402


def main() -> int:
    out_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "samples"
    out_dir.mkdir(parents=True, exist_ok=True)
    sid = "valid-v17-16bus-128dev"
    data = sample_bytes(sid)
    doc = parse_document(data)
    if not doc.ok:
        print("generated sample is invalid:", [d.to_dict() for d in doc.errors])
        return 1
    dtb_path = out_dir / f"{sid}.dtb"
    spec_path = out_dir / f"{sid}.spec.json"
    dtb_path.write_bytes(data)
    spec = dict(LARGE_SAMPLE_SPEC)
    spec["file"] = dtb_path.name
    spec["size_bytes"] = len(data)
    spec["nodes"] = len(doc.nodes)
    spec["properties"] = sum(len(n.props) for n in doc.nodes)
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {dtb_path} ({len(data)} bytes, {len(doc.nodes)} nodes, valid v17)")
    print(f"wrote {spec_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
