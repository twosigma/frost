#!/usr/bin/env python3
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

"""Compare the historical L1D stream bodies with the pinned RTL captures.

The bodies follow the compiled scalar loops, with cache and address sizes
scaled by eight. The 29-cycle L2 data component and 24-cycle DDR path offset
are retained from the original dependent-chase comparison; this tool does
not search parameters. Cycle residuals are positive when the model is slow.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import board_calibration as calibration

sys.path.insert(0, str(calibration.PERF))
import board_workloads
import frost_perf_model as model

SHIFT = 3
BASE = 0x80000000
C = board_workloads.CODE


def region(off):
    """Scale a data region by the capture's cache-size factor."""
    return BASE + (off >> SHIFT)


READ_CLEAN, READ_DIRTY, READ_STEADY = (
    region(0x12000000),
    region(0x13000000),
    region(0x14000000),
)
COPY_CLEAN_SRC, COPY_DIRTY_SRC, COPY_STEADY_SRC = (
    region(0x16000000),
    region(0x17000000),
    region(0x1A000000),
)
ALIAS = (32 << 20) >> SHIFT
WRITE_DIRTY, WRITE_CLEAN, WRITE_STEADY = (
    region(0x1E000000),
    region(0x1F000000),
    region(0x20000000),
)
CHASE_L2, CHASE_DRAM = region(0x22000000), region(0x24000000)
PAIR = (512 << 10) >> SHIFT
STEADY = (8 << 20) >> SHIFT
HOPS = 16384 >> SHIFT
CHASE_L2_WORDS = ((1 << 20) >> SHIFT) // 8
CHASE_DRAM_WORDS = ((64 << 20) >> SHIFT) // 8


def seq_read(b, base, nbytes):
    """Emit the sixteen-load unrolled sequential read body."""
    ptr = b.emit("alu", C)
    acc = [b.emit("alu", C + 4) for _ in range(4)]
    for off in range(0, nbytes, 128):
        # The compiled body at d94 loads twelve words, interleaves the
        # first accumulation group with four more loads, then advances the
        # pointer before the final accumulation group (memprobe_a_sw.S).
        loads = [
            b.emit("load", C + 16 + 4 * k, base + off + 8 * k, (ptr,))
            for k in range(12)
        ]
        for k in range(2):
            acc[k] = b.emit("alu", C + 64 + 4 * k, depends_on=(loads[k], acc[k]))
        loads.append(b.emit("load", C + 72, base + off + 96, (ptr,)))
        acc[2] = b.emit("alu", C + 76, depends_on=(loads[2], acc[2]))
        loads.append(b.emit("load", C + 80, base + off + 104, (ptr,)))
        acc[3] = b.emit("alu", C + 84, depends_on=(loads[3], acc[3]))
        for k in (14, 15):
            loads.append(
                b.emit("load", C + 88 + 4 * (k - 14), base + off + 8 * k, (ptr,))
            )
        for k in range(4, 12):
            acc[k % 4] = b.emit(
                "alu", C + 96 + 4 * (k - 4), depends_on=(loads[k], acc[k % 4])
            )
        ptr = b.emit("alu", C + 128, depends_on=(ptr,))
        for k in range(12, 16):
            acc[k % 4] = b.emit(
                "alu", C + 132 + 4 * (k - 12), depends_on=(loads[k], acc[k % 4])
            )
        b.emit("branch", C + 148, depends_on=(ptr,))


def copy(b, dst, src, nbytes):
    """Emit four load/store groups per iteration."""
    s = b.emit("alu", C)
    d = b.emit("alu", C + 4)
    for off in range(0, nbytes, 128):
        for g in range(4):
            loads = [
                b.emit(
                    "load", C + 16 + 32 * g + 4 * k, src + off + 32 * g + 8 * k, (s,)
                )
                for k in range(4)
            ]
            for k in range(4):
                b.emit(
                    "store",
                    C + 32 + 32 * g + 4 * k,
                    dst + off + 32 * g + 8 * k,
                    (loads[k], d),
                )
        s = b.emit("alu", C + 200, depends_on=(s,))
        d = b.emit("alu", C + 204, depends_on=(d,))
        b.emit("branch", C + 208, depends_on=(s,))


def write(b, base, nbytes):
    """Emit the eight unrolled four-store groups."""
    v = b.emit("alu", C)
    p = b.emit("alu", C + 4)
    for off in range(0, nbytes, 256):
        for g in range(8):
            val = b.emit("alu", C + 16 + 20 * g, depends_on=(v,))
            for k in range(4):
                b.emit(
                    "store",
                    C + 20 + 20 * g + 4 * k,
                    base + off + 32 * g + 8 * k,
                    (val, p),
                )
        v = b.emit("alu", C + 200, depends_on=(v,))
        p = b.emit("alu", C + 204, depends_on=(p,))
        b.emit("branch", C + 208, depends_on=(v,))


def xorshift32(x):
    """Advance the deterministic dependent-chase address generator."""
    x ^= (x << 13) & 0xFFFFFFFF
    x ^= x >> 17
    return (x ^ (x << 5)) & 0xFFFFFFFF


def chase(b, base, words, hops):
    """Emit address dependencies matching the compiled masked-value chase."""
    x = 0x13579BD
    prev = b.emit("alu", C)
    for _ in range(hops):
        m = b.emit("alu", C + 16, depends_on=(prev,))
        a = b.emit("alu", C + 20, depends_on=(m,))
        ld = b.emit("load", C + 24, base + 8 * (x & (words - 1)), (a,))
        t = b.emit("alu", C + 28, depends_on=(ld,))
        t = b.emit("alu", C + 32, depends_on=(t, prev))
        for k in range(6):
            t = b.emit("alu", C + 36 + 4 * k, depends_on=(t,))
        b.emit("alu", C + 64)
        prev = t
        x = xorshift32(x)


class Measured(calibration.MeasuredPipeline):
    """Snapshot the memory counters when the window opens."""

    def _retire(self):
        before = self.window
        super()._retire()
        if before is None and self.window is not None:
            self.snap_l2 = Counter(self.memory.l2.stats)
            self.snap_pf = Counter(self.memory.prefetcher.stats)
            self.snap_l1d = Counter(self.memory.l1d.stats)


def run_body(config, build, dirty, warm_ops_fn=None):
    """Run a scalar loop mirror and measure after its warm-up has retired."""
    b = model.ProgramBuilder()
    marks = build(b)
    ops = b.ops
    warm = warm_ops_fn(ops, marks) if warm_ops_fn else 0
    p = Measured(config, ops, warm)
    p.snap_l2 = Counter()
    p.snap_pf = Counter()
    p.snap_l1d = Counter()
    if dirty is not None:
        calibration.precondition(p, dirty)
    res = p.run(max_cycles=200_000_000)
    _retired, start = p.window if p.window else (0, 0)
    l2 = Counter(res["memory"]["l2"]["stats"])
    l2.subtract(p.snap_l2)
    l1d = Counter(res["memory"]["l1d"]["stats"])
    l1d.subtract(p.snap_l1d)
    prefetcher = Counter(res["memory"]["prefetcher"])
    prefetcher.subtract(p.snap_pf)
    pf = l2.get("prefetch_fills", 0)
    fills = l2.get("fills_issued", 0)
    return dict(
        cycles=res["cycles"] - start,
        window_start=start,
        prefetch_fills=pf,
        fills=fills,
        demand_fills=fills - pf,
        prefetch_declined=l2.get("prefetch_declined", 0),
        dirty_evictions=l2.get("dirty_evictions", 0),
        l2_writebacks=l2.get("writebacks_completed", 0),
        prefetch_fill_share=round(pf / max(1, fills), 3),
        store_lookaheads=l1d.get("store_lookaheads", 0),
        store_records=l1d.get("store_records", 0),
        l1d=dict(l1d),
        l2=dict(l2),
        prefetcher=dict(prefetcher),
    )


def half(ops, marks):
    """Measure the second half, or the warmed chase pass."""
    return marks


def kernels():
    """Return the original priming states, bodies and measured byte counts."""

    def k_read(base):
        return lambda b: seq_read(b, base, PAIR)

    def k_steady_read(b):
        seq_read(b, READ_STEADY, STEADY // 2)
        n = len(b.ops)
        seq_read(b, READ_STEADY + STEADY // 2, STEADY // 2)
        return n

    def k_copy(src):
        return lambda b: copy(b, src + ALIAS, src, PAIR)

    def k_steady_copy(b):
        copy(b, COPY_STEADY_SRC + ALIAS, COPY_STEADY_SRC, STEADY // 2)
        n = len(b.ops)
        copy(
            b,
            COPY_STEADY_SRC + ALIAS + STEADY // 2,
            COPY_STEADY_SRC + STEADY // 2,
            STEADY // 2,
        )
        return n

    def k_write(base):
        return lambda b: write(b, base, PAIR)

    def k_steady_write(b):
        write(b, WRITE_STEADY, STEADY // 2)
        n = len(b.ops)
        write(b, WRITE_STEADY + STEADY // 2, STEADY // 2)
        return n

    def k_chase_l2(b):
        chase(b, CHASE_L2, CHASE_L2_WORDS, HOPS)
        n = len(b.ops)
        chase(b, CHASE_L2, CHASE_L2_WORDS, HOPS)
        return n

    def k_chase_dram(b):
        chase(b, CHASE_DRAM, CHASE_DRAM_WORDS, HOPS)

    return {
        "read_clean": (k_read(READ_CLEAN), 0.0, None, PAIR),
        "read_dirty": (k_read(READ_DIRTY), 1.0, None, PAIR),
        "read_steady_h2": (k_steady_read, 0.0, half, STEADY // 2),
        "write_clean": (k_write(WRITE_CLEAN), 0.0, None, PAIR),
        "write_dirty": (k_write(WRITE_DIRTY), 1.0, None, PAIR),
        "write_steady_h2": (k_steady_write, 0.0, half, STEADY // 2),
        "copy_clean": (k_copy(COPY_CLEAN_SRC), 0.0, None, PAIR),
        "copy_dirty": (k_copy(COPY_DIRTY_SRC), 1.0, None, PAIR),
        "copy_steady_h2": (k_steady_copy, 0.0, half, STEADY // 2),
        "chase_l2": (k_chase_l2, 0.0, half, None),
        "chase_dram": (k_chase_dram, 0.0, None, None),
    }


def config(latency: int) -> Any:
    """Use the original simulation mirror settings without recalibration."""
    base = calibration.load_set(calibration.PERF / "results/vcu118_sync10i")[2]
    return model.with_config(
        base,
        "l1d_stream_699b7068",
        l1d_lookahead_hints=True,
        l1d_recall_controller=True,
        l2_coherent_home=True,
        l2_clock_cycles=1,
        l2_tag_cycles=3,
        l2_data_cycles=29,
        l1d_bytes=16384,
        l2_bytes=262144,
        l2_lookup_interval_cycles=5,
        l2_prefetch_room_delay_cycles=1,
        coherence_release_cycles=4,
        alu_cycles=2,
        ddr=dataclasses.replace(base.ddr, latency_cycles=latency + 24),
    )


def main() -> int:
    """Write predictions and their cycle errors against the captured kernels."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--rtl", type=Path, default=calibration.PERF / "results/l1d_lookahead/rtl.json"
    )
    parser.add_argument("--latencies", type=int, nargs="+", default=[80, 160])
    parser.add_argument(
        "--kernels",
        nargs="+",
        default=[
            "copy_steady_h2",
            "read_steady_h2",
            "write_steady_h2",
            "chase_l2",
            "chase_dram",
        ],
    )
    args = parser.parse_args()
    reference = json.loads(args.rtl.read_text()) if args.rtl.exists() else {}
    sources = [
        Path(__file__),
        calibration.PERF / "frost_perf_model.py",
        calibration.PERF / "tools/board_calibration.py",
        calibration.PERF / "results/vcu118_sync10i/model_config.json",
    ]
    hashes = {
        str(p.relative_to(calibration.PERF)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sources
    }
    rows = []
    for latency in args.latencies:
        cfg = config(latency)
        for name in args.kernels:
            build, dirty, warm, nbytes = kernels()[name]
            result = run_body(cfg, build, dirty, warm)
            units = nbytes // 64 if nbytes else HOPS
            expected = reference.get(str(latency), {}).get(name, {}).get("cycles")
            row = {
                "latency": latency,
                "kernel": name,
                **result,
                "cycles_per_unit": result["cycles"] / units,
                "rtl_cycles": expected,
                "residual": result["cycles"] / expected - 1 if expected else None,
            }
            rows.append(row)
            print(json.dumps(row), flush=True)
    if any(
        hashlib.sha256((calibration.PERF / name).read_bytes()).hexdigest() != digest
        for name, digest in hashes.items()
    ):
        raise RuntimeError("validation sources changed during execution")
    record = {
        "rtl_revision": "699b7068e8e8f192463ea9727266e0248f4c5fff",
        "tolerance": 0.05,
        "l2_data_cycles": 29,
        "ddr_path_cycles": 24,
        "reference_sha256": hashlib.sha256(args.rtl.read_bytes()).hexdigest()
        if args.rtl.exists()
        else None,
        "configurations": {
            str(latency): model.configuration_record(
                config(latency), include_defaults=True
            )
            for latency in args.latencies
        },
        "sources": hashes,
        "points": rows,
        "passed": all(
            row["residual"] is not None and abs(row["residual"]) <= 0.05 for row in rows
        ),
    }
    args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    return 0 if record["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
