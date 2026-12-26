#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Measure FP ownership overlap inside exact frozen benchmark cycle windows."""

import argparse
from collections import Counter, deque
import csv
from itertools import groupby
import json
from pathlib import Path
import re
from typing import Any


def summarize(rows: list[dict[str, int]], expected: int) -> dict[str, Any]:
    """Validate counter boundaries and correlate admissions with tagged completion."""
    reads = [
        r
        for r in rows
        if r["csr_i_csr_read_enable"] and r["csr_i_csr_address"] == 0xC00
    ]
    assert len(reads) == 2
    begin, end = (r["csr_o_csr_read_data_comb"] for r in reads)
    assert end - begin == expected
    rows = [r for r in rows if begin <= r["cycle"] < end]
    assert [r["cycle"] for r in rows] == list(range(begin, end))
    counts: Counter[str] = Counter()
    live: dict[int, deque[dict[str, int]]] = {}
    order: deque[tuple[int, int]] = deque()
    events: list[dict[str, int]] = []
    for row in rows:
        cycle = row["cycle"]
        fp = bool(row["fp_context_valid_q"])
        memory = bool(row["unit_vmu_busy_q"])
        counts[
            "fp_and_memory"
            if fp and memory
            else "fp_only"
            if fp
            else "memory_only"
            if memory
            else "neither"
        ] += 1
        counts["two_fp_contexts"] += row["fp_context_valid_q"] == 3
        counts["broadcast_write_conflict"] += bool(
            row["fp_broadcast_pending_q"] and row["fp_stream_we_q"]
        )
        if row["fp_context_done"]:
            ident = row["fp_context_done_id"]
            owner = live[ident].popleft()
            assert order.popleft() == (ident, owner["start"])
            if not live[ident]:
                del live[ident]
            owner.update(
                end=cycle, duration=cycle - owner["start"], flags=row["fp_o_flags"]
            )
            assert bool(owner["flags"]) == bool(row["fp_o_flags_valid"])
            events.append(owner)
        if row["unit_pop_fp_exec"]:
            ident = row["fp_allocate_id"]
            retiring = (
                row.get("fp_context_head", -1) if row.get("fp_context_retiring") else -1
            )
            assert ident not in live or ident == retiring
            rw, wr = row["unit_e_rw_mask"], row["unit_e_wr_mask"]
            forwarded = 0
            for old_id, owners in live.items():
                if old_id == retiring:
                    continue
                assert len(owners) == 1
                older = owners[0]
                if (rw & older["wr"]) | (wr & older["rw"]):
                    assert row.get("fp_forward_mask", 0) & older["wr"] == older["wr"], (
                        "register hazard without forwarding",
                        cycle,
                    )
                    assert row.get("fp_context_finished_q", 0) >> old_id & 1
                    assert row["unit_e_vstart"] == older["vstart"] == 0
                    assert row["unit_e_insn"] >> 25 & older["insn"] >> 25 & 1
                    assert (row["unit_e_vtype"] >> 3 & 7) == older["sew"]
                    assert row["unit_e_vl"] <= older["vl"]
                    forwarded += 1
            assert not row["unit_vmu_hazard"]
            counts["admissions"] += 1
            counts["forwarded_admissions"] += forwarded
            counts["admit_while_fp_live"] += bool(live)
            counts["admit_while_returns_drain"] += bool(
                row["fp_tag_count_q"]
                or row.get("fp_return_valid_q", 0)
                or row.get("fp_stream_result", 0)
                or row["fp_stream_we_q"]
            )
            counts["admit_while_vmu_live"] += memory
            live.setdefault(ident, deque()).append(
                dict(
                    start=cycle,
                    insn=row["unit_e_insn"],
                    rw=rw,
                    wr=wr,
                    vl=row["unit_e_vl"],
                    vstart=row["unit_e_vstart"],
                    sew=row["unit_e_vtype"] >> 3 & 7,
                )
            )
            order.append((ident, cycle))
    assert not live, live
    assert len(events) == counts["admissions"]
    assert (
        sum(counts[k] for k in ("fp_and_memory", "fp_only", "memory_only", "neither"))
        == expected
    )
    return dict(
        cycles=expected,
        interval=[begin, end],
        activity=dict(counts),
        instructions=events,
    )


def main() -> None:
    """Read the unmodified binary's UART rows and matching counter trace."""
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("trace", "uart", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--vlen", type=int, choices=(128, 256, 512), required=True)
    args = parser.parse_args()
    counts = {
        int(m[5]): dict(name=m[1], scalar=int(m[3]), vector=int(m[4]))
        for m in re.finditer(
            r"PAIR (\w+) vlen=(\d+) scalar=(\d+) vector=(\d+) ratio=[\d.]+ id=(\d+)",
            args.uart.read_text(),
        )
        if int(m[2]) == args.vlen
    }
    assert len(counts) == 53
    results: dict[str, Any] = {}
    with args.trace.open() as source:
        for marker, group in groupby(
            csv.DictReader(source), key=lambda r: int(r["marker"])
        ):
            rows = [{k: int(v) for k, v in row.items()} for row in group]
            pair = counts[marker // 2]
            side = "vector" if marker % 2 else "scalar"
            assert side not in results.get(str(pair["name"]), {})
            results.setdefault(str(pair["name"]), {})[side] = summarize(
                rows, int(pair[side])
            )
    assert len(results) == 15 and all(
        set(p) == {"scalar", "vector"} for p in results.values()
    )
    args.output.write_text(
        json.dumps(dict(vlen=args.vlen, pairs=results), indent=2) + "\n"
    )


if __name__ == "__main__":
    main()
