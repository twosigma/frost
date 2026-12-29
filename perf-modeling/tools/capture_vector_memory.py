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

"""Capture read, store and dependent-load references from the native RTL runner."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
PROBE_MONITOR = ROOT / "perf-modeling/rtl/vector_memory_probe.sv"
PROBE_APP = ROOT / "sw/apps/vector_memory_probe"
BASE = 0x8000_0000
LINES = 4096
LINE_BYTES = 64
SECTOR_BYTES = 32
SECTORS = LINES * 2
CHASE_LOADS = 256
STORE_MODES: dict[str, int] = {
    "copy_dep": 1,
    "copy_indep": 2,
    "mixed": 3,
}
DEFAULT_READ_CASES = [(8, 40), (4, 80), (8, 80), (16, 80), (8, 160)]
DEFAULT_V512_READ_CASES = [(8, 40), (8, 80)]
DEFAULT_STORE_DELAYS = (40, 80)
DEFAULT_STORE_VLENS = (256, 512)
DEFAULT_HOLDOUT_CASES = (
    ("copy_dep", 256, 1, 8, 60),
    ("copy_indep", 256, 1, 8, 60),
    ("mixed", 256, 1, 8, 60),
    ("copy_dep", 256, 2, 8, 60),
    ("copy_indep", 256, 2, 8, 60),
    ("mixed", 256, 2, 8, 60),
    ("copy_dep", 256, 4, 8, 115),
    ("copy_indep", 256, 4, 8, 115),
    ("mixed", 256, 4, 8, 115),
)


def write_memory_image(path: Path) -> None:
    """Put the same deterministic pointer tour in two disjoint DDR regions."""
    order = list(range(LINES))
    state = 0x8642_5391
    for i in range(LINES - 1, 0, -1):
        state ^= (state << 13) & 0xFFFF_FFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFF_FFFF
        j = state % (i + 1)
        order[i], order[j] = order[j], order[i]
    start = order.index(0)
    tour = order[start:] + order[:start]
    links = [0] * LINES
    for here, following in zip(tour, tour[1:] + tour[:1], strict=True):
        links[here] = following
    links[tour[CHASE_LOADS - 1]] = 0
    with path.open("w", encoding="ascii") as image:
        for region in range(2):
            for i, next_line in enumerate(links):
                print(f"@{16 * (region * LINES + i):08x}", file=image)
                print(
                    f"{BASE + LINE_BYTES * (region * LINES + next_line):08x} 00000000",
                    file=image,
                )


@dataclass(frozen=True)
class Event:
    """A clock edge and its sampled fields, in trace order."""

    cycle: int
    name: str
    fields: tuple[str, ...]


def events(path: Path) -> list[Event]:
    """Read the sampled clock edges and their payloads."""
    with path.open(encoding="ascii") as log:
        return [
            Event(int(fields[0]), fields[1], tuple(fields[2:]))
            for line in log
            if (fields := line.split())
        ]


def in_window(log: Iterable[Event], start: int, end: int) -> list[Event]:
    """Select the events within the inclusive VMU window."""
    return [event for event in log if start <= event.cycle <= end]


def peak_live(
    log: Iterable[Event],
    start: int,
    end: int,
    issue: str,
    reply: str,
    issue_id: int,
    reply_id: int,
) -> int:
    """Count each request from its handshake to the matching response."""
    live: set[int] = set()
    peak = 0
    for event in log:
        if event.cycle > end:
            break
        if event.name == issue:
            identity = int(event.fields[issue_id])
            assert identity not in live
            live.add(identity)
        if event.name == reply:
            identity = int(event.fields[reply_id])
            if identity in live:
                live.remove(identity)
        if event.cycle >= start:
            peak = max(peak, len(live))
    return peak


def stream_record(
    client: list[Event],
    home: list[Event],
    start: int,
    end: int,
    cycles: int,
    *,
    vlen: int = 256,
) -> dict[str, object]:
    """Count sector traffic and the shared array turns within the VMU window."""
    commands = LINES * LINE_BYTES // ((vlen // 8) * 8)
    client_window = in_window(client, start, end)
    home_window = in_window(home, start, end)
    counts = Counter(event.name for event in client_window)
    demands = [event for event in client_window if event.name == "request"]
    addresses = sorted(int(event.fields[0], 16) for event in demands)
    assert addresses == list(range(BASE, BASE + LINES * LINE_BYTES, SECTOR_BYTES))
    assert counts["command"] == counts["done"] == commands
    assert counts["request"] == counts["reply"] == counts["writeback"] == SECTORS
    decision = [event for event in home_window if event.name == "decision"]
    vector_decision = [event for event in decision if event.fields[2] == "7"]
    tags = [event for event in home_window if event.name == "tag"]
    same_line_gap: Counter[int] = Counter()
    other_gap: Counter[int] = Counter()
    for previous, following in zip(tags, tags[1:], strict=False):
        prev_line = int(previous.fields[0], 16) // LINE_BYTES
        next_line = int(following.fields[0], 16) // LINE_BYTES
        counts_by_gap = same_line_gap if prev_line == next_line else other_gap
        counts_by_gap[following.cycle - previous.cycle] += 1

    return {
        "cycles": cycles,
        "vmu_cycles": end - start + 1,
        "lookups": len(tags),
        "vector_lookups": len(vector_decision),
        "vector_hits": sum(event.fields[3] == "1" for event in vector_decision),
        "vector_parallel_reads_kept": sum(
            event.fields[7] == "1" for event in vector_decision
        ),
        "vector_fill_joins": sum(event.fields[5] == "1" for event in vector_decision),
        "prefetch_lookups": sum(event.fields[4] == "1" for event in decision),
        "prefetch_fills": sum(
            event.fields[4] == event.fields[6] == "1" for event in decision
        ),
        "extra_array_row_turns": sum(event.name == "row" for event in home_window),
        "sector_beats": counts["reply"],
        "vrf_beats": counts["writeback"],
        "ddr_reads": sum(event.name == "memory" for event in home_window),
        "peak_live_contexts": max(int(event.fields[2]) for event in demands),
        "peak_live_sector_slots": max(int(event.fields[3]) for event in demands),
        "peak_sector_reads": peak_live(client, start, end, "request", "reply", 1, 0),
        "peak_ddr_reads": peak_live(home, start, end, "memory", "return", 1, 0),
        "same_line_lookup_gaps": dict(sorted(same_line_gap.items())),
        "other_lookup_gaps": dict(sorted(other_gap.items())),
    }


def store_window_record(
    client: list[Event],
    home: list[Event],
    start: int,
    end: int,
    cycles: int,
    *,
    expected_commands: int,
    expected_read_sectors: int,
    expected_write_sectors: int,
) -> dict[str, object]:
    """Count read and write sector traffic and home lookups for a store workload."""
    client_window = in_window(client, start, end)
    home_window = in_window(home, start, end)
    counts = Counter(event.name for event in client_window)
    demands = [event for event in client_window if event.name == "request"]
    total_sectors = expected_read_sectors + expected_write_sectors
    assert counts["command"] == counts["done"] == expected_commands
    assert counts["request"] == counts["reply"] == total_sectors
    assert counts["writeback"] == expected_read_sectors
    decision = [event for event in home_window if event.name == "decision"]
    read_dec = [event for event in decision if event.fields[2] == "7"]
    write_dec = [event for event in decision if event.fields[2] == "8"]
    tags = [event for event in home_window if event.name == "tag"]
    return {
        "cycles": cycles,
        "vmu_cycles": end - start + 1,
        "useful_bytes": total_sectors * SECTOR_BYTES,
        "lookups": len(tags),
        "vector_read_lookups": len(read_dec),
        "vector_write_lookups": len(write_dec),
        "vector_hits": sum(event.fields[3] == "1" for event in read_dec + write_dec),
        "vector_write_hits": sum(event.fields[3] == "1" for event in write_dec),
        "vector_fill_joins": sum(
            event.fields[5] == "1" for event in read_dec + write_dec
        ),
        "prefetch_lookups": sum(event.fields[4] == "1" for event in decision),
        "prefetch_fills": sum(
            event.fields[4] == event.fields[6] == "1" for event in decision
        ),
        "extra_array_row_turns": sum(event.name == "row" for event in home_window),
        "sector_beats": counts["reply"],
        "vrf_beats": counts["writeback"],
        "ddr_reads": sum(event.name == "memory" for event in home_window),
        "peak_live_contexts": max(int(event.fields[2]) for event in demands),
        "peak_live_sector_slots": max(int(event.fields[3]) for event in demands),
        "peak_ddr_reads": peak_live(home, start, end, "memory", "return", 1, 0),
    }


def hit_witness(
    client: list[Event], home: list[Event], start: int, end: int
) -> dict[str, int]:
    """Follow the first two resident sectors through the array and reply path."""
    client_window = in_window(client, start, end)
    home_window = in_window(home, start, end)
    addr = f"{BASE:08x}"
    sibling = f"{BASE + SECTOR_BYTES:08x}"
    request = next(event for event in client_window if event.name == "request")
    tag = next(
        event
        for event in home_window
        if event.name == "tag" and event.fields[0] == addr
    )
    token = tag.fields[1]
    demand = next(
        event
        for event in home_window
        if event.name == "demand" and event.fields[:2] == (addr, "7")
    )
    want = {
        "decision": (addr, token, "7", "1"),
        "data": (token,),
        "probe": (addr,),
        "probe_reply": (addr,),
        "grant": (addr, demand.fields[2]),
        "release": (addr, demand.fields[2]),
    }
    result = {
        "request": request.cycle - start,
        "demand": demand.cycle - 1 - start,
        "tag": tag.cycle - start,
    }
    for name, fields in want.items():
        result[name] = next(
            event.cycle - start
            for event in home_window
            if event.cycle >= tag.cycle
            and event.name == name
            and event.fields[: len(fields)] == fields
        )
    result["sibling_tag"] = next(
        event.cycle - start
        for event in home_window
        if event.name == "tag" and event.fields[0] == sibling
    )
    result["client_reply"] = next(
        event.cycle - start
        for event in client_window
        if event.name == "reply" and event.fields == (request.fields[1],)
    )
    result["first_writeback"] = next(
        event.cycle - start for event in client_window if event.name == "writeback"
    )
    result["first_command_done"] = next(
        event.cycle - start for event in client_window if event.name == "done"
    )
    return result


def chase_record(
    home: list[Event],
    after: int,
    base: int,
    cycles: int,
) -> dict[str, object]:
    """Measure the scalar GetS interval independently of branch or L1D time."""
    requests: dict[str, int] = {}
    times: list[int] = []
    for event in home:
        if event.cycle <= after or event.name not in ("demand", "grant"):
            continue
        addr, opcode = (
            event.fields[0],
            event.fields[1 if event.name == "demand" else 2],
        )
        if not base <= int(addr, 16) < base + LINES * LINE_BYTES:
            continue
        if event.name == "demand" and opcode == "0":
            # The home exposes o_accepted one edge after the D handshake.
            requests[addr] = event.cycle - 1
        elif event.name == "grant" and opcode == "0" and addr in requests:
            times.append(event.cycle - requests.pop(addr))
            if len(times) == CHASE_LOADS:
                break
    assert len(times) == CHASE_LOADS
    return {
        "cycles": cycles,
        "gets": len(times),
        "d_to_g_cycles": median(times),
        "d_to_g_min": min(times),
        "d_to_g_max": max(times),
    }


def collect(run: Path, fills: int, delay: int, *, vlen: int = 256) -> dict[str, object]:
    """Require a completed RTL read+chase run and aggregate its two stream windows."""
    commands = LINES * LINE_BYTES // ((vlen // 8) * 8)
    uart = (run / "uart.txt").read_text(encoding="ascii")
    simulator = (run / "sim.txt").read_text(encoding="ascii")
    assert "enabled after reset" in simulator
    assert "<<PASS>>" in uart and "<<FAIL>>" not in uart
    assert f"DDR latency={delay} jitter=0 reorder=0" in uart
    clocks = re.search(r"^VECTOR_MEMORY (\d+) (\d+) (\d+) (\d+)$", uart, re.M)
    assert clocks is not None
    cold_cycles, hot_cycles, hot_chain, cold_chain = map(int, clocks.groups())
    client = events(run / "client-events.txt")
    home = events(run / "home-events.txt")
    begins = [event.cycle for event in client if event.name == "command"]
    ends = [event.cycle for event in client if event.name == "done"]
    assert len(begins) == len(ends) == 2 * commands
    cold = stream_record(
        client, home, begins[0], ends[commands - 1], cold_cycles, vlen=vlen
    )
    hot = stream_record(client, home, begins[commands], ends[-1], hot_cycles, vlen=vlen)
    assert hot["vector_hits"] == SECTORS and hot["ddr_reads"] == 0
    assert cold["ddr_reads"] and cold["prefetch_fills"]
    record: dict[str, object] = {
        "fills": fills,
        "ddr_latency_cycles": delay,
        "cold": cold,
        "resident": hot,
        "resident_first_command": hit_witness(client, home, begins[commands], ends[-1]),
        "resident_chain": chase_record(home, ends[-1], BASE, hot_chain),
        "cold_chain": chase_record(
            home, ends[-1], BASE + LINES * LINE_BYTES, cold_chain
        ),
    }
    if vlen != 256:
        record["vlen"] = vlen
    provenance = _load_provenance(run)
    if provenance is not None:
        record["provenance"] = provenance
    return record


def collect_store(
    run: Path,
    workload: str,
    vlen: int,
    fills: int,
    delay: int,
    *,
    lmul: int = 8,
) -> dict[str, object]:
    """Require a completed RTL store run and aggregate its cold and resident windows."""
    group_bytes = (vlen // 8) * lmul
    if workload == "mixed":
        read_bytes = LINES * LINE_BYTES
        write_bytes = (LINES // 2) * LINE_BYTES
    else:
        read_bytes = (LINES // 2) * LINE_BYTES
        write_bytes = (LINES // 2) * LINE_BYTES
    commands = (read_bytes + write_bytes) // group_bytes
    uart = (run / "uart.txt").read_text(encoding="ascii")
    simulator = (run / "sim.txt").read_text(encoding="ascii")
    assert "enabled after reset" in simulator
    assert "<<PASS>>" in uart and "<<FAIL>>" not in uart
    assert f"DDR latency={delay} jitter=0 reorder=0" in uart
    clocks = re.search(rf"^VECTOR_STORE {re.escape(workload)} (\d+) (\d+)$", uart, re.M)
    assert clocks is not None, uart
    cold_cycles, hot_cycles = map(int, clocks.groups())
    client = events(run / "client-events.txt")
    home = events(run / "home-events.txt")
    begins = [event.cycle for event in client if event.name == "command"]
    ends = [event.cycle for event in client if event.name == "done"]
    assert len(begins) == len(ends) == 2 * commands
    cold = store_window_record(
        client,
        home,
        begins[0],
        ends[commands - 1],
        cold_cycles,
        expected_commands=commands,
        expected_read_sectors=read_bytes // SECTOR_BYTES,
        expected_write_sectors=write_bytes // SECTOR_BYTES,
    )
    hot = store_window_record(
        client,
        home,
        begins[commands],
        ends[-1],
        hot_cycles,
        expected_commands=commands,
        expected_read_sectors=read_bytes // SECTOR_BYTES,
        expected_write_sectors=write_bytes // SECTOR_BYTES,
    )
    assert hot["ddr_reads"] == 0
    assert cold["ddr_reads"]
    record: dict[str, object] = {
        "workload": workload,
        "vlen": vlen,
        "lmul": lmul,
        "fills": fills,
        "ddr_latency_cycles": delay,
        "useful_bytes": read_bytes + write_bytes,
        "cold": cold,
        "resident": hot,
    }
    provenance = _load_provenance(run)
    if provenance is not None:
        record["provenance"] = provenance
    return record


def _build_native(build: Path, vlen: int, fills: int) -> Path:
    subprocess.run(
        [
            "make",
            "-C",
            str(ROOT / "hw/sim/native"),
            "build",
            "RUNTIME_DDR=1",
            "SIM_FAST_MAINT=0",
            "DDR_MODEL_BYTES=1048576",
            f"SIM_BUILD={build}",
            "CXX_OPT_FAST=-O2",
            "FROST_VERILATOR_EXTRA_ARGS="
            f"-GVECTOR=1 -GVLEN={vlen} -GVECTOR_ADVERTISE=1 -GCLK_FREQ_HZ=4000000 "
            f"-GL2_NUM_MSHR={fills} {PROBE_MONITOR}",
        ],
        check=True,
        timeout=360,
    )
    return build / "model_t1_a1_s0_d1_host/frost-native"


def _build_probe(
    build_app: Path, stage_dir: Path, vlen: int, mode: int, *, lmul: int = 8
) -> None:
    for name in ("Makefile", "main.c", "loops.S"):
        shutil.copyfile(PROBE_APP / name, build_app / name)
    subprocess.run(
        ["make", "-C", str(build_app), "clean"],
        check=True,
        timeout=60,
    )
    subprocess.run(
        [
            "make",
            "-C",
            str(build_app),
            "MEM_CONFIG=bram",
            f"PROBE_VLEN={vlen}",
            f"PROBE_LMUL={lmul}",
            f"PROBE_MODE={mode}",
        ],
        check=True,
        timeout=60,
    )
    stage_dir.mkdir(parents=True, exist_ok=True)
    for artifact in build_app.iterdir():
        if artifact.is_file() and artifact.name.startswith("sw"):
            shutil.copyfile(artifact, stage_dir / artifact.name)
    write_memory_image(stage_dir / "sw_ddr.mem")


def _store_run_dir(
    out: Path, workload: str, vlen: int, lmul: int, fills: int, delay: int
) -> Path:
    if lmul == 8:
        return out / f"rtl-{workload}-v{vlen}-fills{fills}-delay{delay}"
    return out / f"rtl-{workload}-v{vlen}-m{lmul}-fills{fills}-delay{delay}"


def _git_provenance() -> dict[str, object]:
    """Capture the checkout revision and cleanliness at simulation time."""
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, timeout=10, text=True
    ).strip()
    dirty = bool(
        subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=ROOT, timeout=10, text=True
        ).strip()
    )
    return {"git_commit": commit, "git_dirty": dirty}


def _load_provenance(run: Path) -> dict[str, object] | None:
    meta = run / "meta.json"
    if not meta.is_file():
        return None
    loaded: dict[str, object] = json.loads(meta.read_text(encoding="ascii"))
    return loaded


def _common_rtl_revision(rows: list[dict[str, object]]) -> str | None:
    """Emit the shared git revision only when every row records the same known one."""
    if not rows:
        return None
    revs: set[str] = set()
    for row in rows:
        prov = row.get("provenance")
        if not isinstance(prov, dict):
            return None
        commit = prov.get("git_commit")
        if not isinstance(commit, str) or not commit:
            return None
        revs.add(commit)
    return next(iter(revs)) if len(revs) == 1 else None


def _run_native(
    frost_bin: Path,
    app_dir: Path,
    run: Path,
    delay: int,
    *,
    meta: dict[str, object] | None = None,
) -> None:
    run.mkdir(parents=True, exist_ok=True)
    if meta is not None:
        (run / "meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="ascii"
        )
    with (run / "uart.txt").open("w") as uart, (run / "sim.txt").open("w") as sim:
        subprocess.run(
            [
                str(frost_bin),
                "--max-cycles",
                "500000",
                "--mem-dir",
                str(app_dir),
                f"+DDR_MODEL_LATENCY={delay}",
                f"+vector_probe_dir={run}",
            ],
            stdout=uart,
            stderr=sim,
            check=True,
            timeout=300,
        )


def simulate(
    out: Path,
    read_cases: list[tuple[int, int]],
    *,
    v512_read_cases: list[tuple[int, int]],
    store_cases: list[tuple[str, int, int, int, int]],
) -> None:
    """Build each (VLEN, fill) geometry once, then run all requested fixed-delay cases."""
    geometries: set[tuple[int, int]] = {(256, fills) for fills, _ in read_cases}
    geometries.update((512, fills) for fills, _ in v512_read_cases)
    geometries.update((vlen, fills) for _, vlen, _, fills, _ in store_cases)
    git_info = _git_provenance()

    def build_meta(
        vlen: int, lmul: int, fills: int, delay: int, mode: int
    ) -> dict[str, object]:
        return {
            **git_info,
            "build_settings": {
                "vlen": vlen,
                "lmul": lmul,
                "probe_mode": mode,
                "l2_num_mshr": fills,
                "ddr_latency_cycles": delay,
                "runtime_ddr": 1,
                "sim_fast_maint": 0,
                "ddr_model_bytes": 1048576,
            },
            # Assumed RTL defaults (not overridden on the native build command line).
            "assumed_rtl_defaults": {
                "l2_vector_prefetch_inflight": 6,
                "vector_prefetch_interval": 15,
            },
        }

    with tempfile.TemporaryDirectory(
        prefix=".vector-memory-", dir=ROOT / "sw/apps"
    ) as temp:
        build_app = Path(temp)
        apps: dict[tuple[int, int, int], Path] = {}
        needed_apps: set[tuple[int, int, int]] = set()
        if read_cases:
            needed_apps.add((256, 8, 0))
        if v512_read_cases:
            needed_apps.add((512, 8, 0))
        for workload, vlen, lmul, _, _ in store_cases:
            needed_apps.add((vlen, lmul, STORE_MODES[workload]))
        for vlen, lmul, mode in sorted(needed_apps):
            stage = out / "apps" / f"app-v{vlen}-m{lmul}-mode{mode}"
            _build_probe(build_app, stage, vlen, mode, lmul=lmul)
            apps[(vlen, lmul, mode)] = stage

        for vlen, fills in sorted(geometries):
            build_dir = out / (
                f"build-{fills}" if vlen == 256 else f"build-v{vlen}-{fills}"
            )
            frost_bin = _build_native(build_dir, vlen, fills)
            jobs: list[tuple[Path, Path, int, dict[str, object]]] = []
            if vlen == 256:
                for case_fills, delay in read_cases:
                    if case_fills == fills:
                        jobs.append(
                            (
                                apps[(256, 8, 0)],
                                out / f"rtl-fills{fills}-delay{delay}",
                                delay,
                                build_meta(256, 8, fills, delay, 0),
                            )
                        )
            else:
                for case_fills, delay in v512_read_cases:
                    if case_fills == fills:
                        jobs.append(
                            (
                                apps[(vlen, 8, 0)],
                                out / f"rtl-v{vlen}-fills{fills}-delay{delay}",
                                delay,
                                build_meta(vlen, 8, fills, delay, 0),
                            )
                        )
            for workload, case_vlen, lmul, case_fills, delay in store_cases:
                if case_vlen == vlen and case_fills == fills:
                    mode = STORE_MODES[workload]
                    jobs.append(
                        (
                            apps[(vlen, lmul, mode)],
                            _store_run_dir(out, workload, vlen, lmul, fills, delay),
                            delay,
                            build_meta(vlen, lmul, fills, delay, mode),
                        )
                    )
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(
                        _run_native, frost_bin, app_dir, run_dir, delay, meta=meta
                    )
                    for app_dir, run_dir, delay, meta in jobs
                ]
                for fut in futs:
                    fut.result()


def main() -> None:
    """Run the reference scenarios or collect their existing traces."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument(
        "--case", nargs=2, type=int, metavar=("FILLS", "DELAY"), action="append"
    )
    parser.add_argument(
        "--no-stores",
        action="store_true",
        help=(
            "Omit stores and VLEN 512 from the default sweep. "
            "Explicit --case always runs only VLEN 256 reads and chases."
        ),
    )
    parser.add_argument(
        "--holdouts-only",
        action="store_true",
        help="Run and collect only the LMUL 1, 2 and 4 holdout store points.",
    )
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if args.holdouts_only:
        holdout_cases = list(DEFAULT_HOLDOUT_CASES)
        if not args.collect_only:
            simulate(out, [], v512_read_cases=[], store_cases=holdout_cases)
        holdouts = [
            collect_store(
                _store_run_dir(out, workload, vlen, lmul, fills, delay),
                workload,
                vlen,
                fills,
                delay,
                lmul=lmul,
            )
            for workload, vlen, lmul, fills, delay in holdout_cases
        ]
        payload: dict[str, object] = {
            "rtl_revision": _common_rtl_revision(holdouts),
            "holdout_points": holdouts,
        }
        (out / "holdout_points.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="ascii"
        )
        return
    read_cases = args.case or list(DEFAULT_READ_CASES)
    include_extra = not args.no_stores and args.case is None
    v512_read_cases = list(DEFAULT_V512_READ_CASES) if include_extra else []
    store_cases = (
        [
            (workload, vlen, 8, 8, delay)
            for workload in ("copy_dep", "copy_indep", "mixed")
            for vlen in DEFAULT_STORE_VLENS
            for delay in DEFAULT_STORE_DELAYS
        ]
        if include_extra
        else []
    )
    holdout_cases = list(DEFAULT_HOLDOUT_CASES) if include_extra else []
    if not args.collect_only:
        simulate(
            out,
            read_cases,
            v512_read_cases=v512_read_cases,
            store_cases=store_cases + holdout_cases,
        )
    points = [
        collect(out / f"rtl-fills{fills}-delay{delay}", fills, delay, vlen=256)
        for fills, delay in sorted(read_cases)
    ]
    vlen512_points = [
        collect(out / f"rtl-v512-fills{fills}-delay{delay}", fills, delay, vlen=512)
        for fills, delay in sorted(v512_read_cases)
    ]
    store_points = [
        collect_store(
            _store_run_dir(out, workload, vlen, lmul, fills, delay),
            workload,
            vlen,
            fills,
            delay,
            lmul=lmul,
        )
        for workload, vlen, lmul, fills, delay in store_cases
    ]
    holdout_points = [
        collect_store(
            _store_run_dir(out, workload, vlen, lmul, fills, delay),
            workload,
            vlen,
            fills,
            delay,
            lmul=lmul,
        )
        for workload, vlen, lmul, fills, delay in holdout_cases
    ]
    revision = _common_rtl_revision(
        [*points, *vlen512_points, *store_points, *holdout_points]
    )
    data: dict[str, object] = {
        "rtl_revision": revision,
        "vlen": 256,
        "lmul": 8,
        "line_bytes": LINE_BYTES,
        "sector_bytes": SECTOR_BYTES,
        "stream_bytes": LINES * LINE_BYTES,
        "chase_loads": CHASE_LOADS,
        "points": points,
    }
    if vlen512_points:
        data["vlen512_points"] = vlen512_points
    if store_points:
        data["store_points"] = store_points
    if holdout_points:
        data["holdout_points"] = holdout_points
    (out / "vector_memory.json").write_text(
        json.dumps(data, indent=2) + "\n", encoding="ascii"
    )


if __name__ == "__main__":
    main()
