"""Optimized address-map construction for the ``optimized`` service mode.

Interval decoding is shared verbatim with the baseline parser
(:func:`dtbparse._decode_reg_intervals`), so every diagnostic — code,
offset and ordering — is identical.  Only the pairwise node-reg overlap
scan is replaced: the baseline is an O(N^2) nested loop; this module uses
a sweep line with an active-interval set, O(N log N + K) where K is the
number of overlapping pairs.  The returned ``node_overlaps`` list is
reordered to the exact ``(i, j)`` list order the naive scan produces, so
both modes serialize the same analysis.
"""

from __future__ import annotations

import heapq
from typing import Dict, List, Tuple

from .dtbparse import (
    AddressMap,
    DtbDocument,
    Diagnostic,
    RegInterval,
    _decode_reg_intervals,
)


def _sweep_overlap_index_pairs(others: List[RegInterval]) -> List[Tuple[int, int]]:
    """Return overlapping ``(i, j)`` index pairs (i<j) in naive-scan order.

    Intervals are half-open ``[address, end)``; touching at an endpoint is
    not an overlap (same strict predicate as the baseline).
    """
    n = len(others)
    if n < 2:
        return []

    # Sort indices by (address, end, original index).  Equal addresses are
    # all mutually overlapping because every interval has positive size.
    order = sorted(range(n), key=lambda k: (others[k].address, others[k].end, k))

    # Min-heap of (end, index) for intervals whose start has been swept.
    active: List[Tuple[int, int]] = []
    # Expiry cursor is unnecessary: we lazily drop ended intervals while
    # querying.  `active` may contain expired entries; filter on the fly.
    raw_pairs: List[Tuple[int, int]] = []

    for pos, j in enumerate(order):
        cur = others[j]
        # Drop active intervals that end at or before this start.
        while active and active[0][0] <= cur.address:
            heapq.heappop(active)
        # Every still-active interval starts <= cur.address (sweep order)
        # and ends > cur.address -> it overlaps cur.
        for _end, i in active:
            a, b = (i, j) if i < j else (j, i)
            raw_pairs.append((a, b))
        heapq.heappush(active, (cur.end, j))

    # Reproduce the baseline nested-loop ordering: by first index then second.
    raw_pairs.sort()
    return raw_pairs


def build_address_map_fast(doc: DtbDocument) -> AddressMap:
    """Drop-in faster equivalent of :func:`dtbparse.build_address_map`."""
    diags: List[Diagnostic] = []
    intervals, enabled, disabled = _decode_reg_intervals(doc, diags)

    memory_iv = [i for i in intervals if i.is_memory]
    others = [i for i in intervals if not i.is_memory]

    pairs = _sweep_overlap_index_pairs(others)
    overlaps: List[Tuple[RegInterval, RegInterval]] = [
        (others[i], others[j]) for i, j in pairs
    ]

    return AddressMap(
        intervals=intervals,
        memory_intervals=memory_iv,
        enabled_paths=enabled,
        disabled_paths=disabled,
        diagnostics=diags,
        node_overlaps=overlaps,
    )


def intervals_contain_fast(start: int, end: int, union: List[Tuple[int, int]]) -> bool:
    """Same predicate as ``contained_in_union`` (union already merged)."""
    for a, b in union:
        if start >= a and end <= b:
            return True
    return False
