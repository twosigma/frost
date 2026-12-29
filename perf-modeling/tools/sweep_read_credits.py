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

"""Sweep a shared read window across one or two interleaved DDR channels."""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import random
import sys
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import cache, partial
from pathlib import Path
from typing import Any

PERF = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PERF))
import frost_perf_model as model  # noqa: E402
from vector_memory import (  # noqa: E402
    PREFETCH_INTERVAL,
    VECTOR_FILL_BUDGET,
    VectorHome,
    VectorPrefetcher,
    prime_resident_line,
)

READS = (8, 16, 24, 32, 40, 48)
CHANNELS = (1, 2)
STRIPES = (64, 256)
VLENS = (256, 512)
LMULS = (8, 4, 1)
LOOKUP_CYCLES = (5, 4, 3)
CURRENT_LOOKUP_CYCLES = 4
LATENCIES = (60, 80, 100)
FITTED_LATENCIES = (41, 115)
ROW_HIT_RATES = (0.5625, 0.75, 0.9375)
NOMINAL = (80, 0.75)
ROW_MISS_CYCLES = 8
LINE = 64
SECTOR = 32
CHANNEL_RATES = (16, 32, 64)
REFERENCE_RATE = CHANNEL_RATES[0]
TRANSPORT_OWNERS = 128
BUFFER = 0x9000_0000
BUFFER_SPACING = 2 << 20
PACKED_BYTES = {"Q4_0": 18, "Q8_0": 34}  # 32 weights and one FP16 scale
WORKLOADS = (
    "Q4_0_2streams",
    "Q4_0_4streams",
    "Q8_0_2streams",
    "Q8_0_4streams",
    "copy",
    "mixed",
    "pointer_chase",
)
EVIDENCE = "model extrapolation"
SATURATION = 0.95


@dataclass(frozen=True)
class Command:
    """One aligned vector span or an eight-byte pointer load."""

    address: int
    size: int
    write: bool = False
    after: int | None = None


def vector_commands(workload: str, vlen: int, lmul: int = 1) -> list[Command]:
    """Build packed scans, a four-group copy, or two groups per store."""
    width = vlen // 8 * lmul
    blocks = 512
    if workload.startswith(("Q4_0_", "Q8_0_")):
        encoding, streams = workload.rsplit("_", 1)
        return [
            Command(BUFFER + stream * BUFFER_SPACING + offset, width)
            for offset in range(0, blocks * PACKED_BYTES[encoding], width)
            for stream in range(int(streams.removesuffix("streams")))
        ]
    offsets = range(0, blocks * LINE, width)
    if workload == "copy":
        commands: list[Command] = []
        for group in itertools.batched(offsets, 4):
            first = len(commands)
            commands.extend(Command(BUFFER + offset, width) for offset in group)
            commands.extend(
                Command(BUFFER + BUFFER_SPACING + offset, width, True, first + index)
                for index, offset in enumerate(group)
            )
        return commands
    if workload == "mixed":
        return [
            Command(BUFFER + stream * BUFFER_SPACING + offset, width, stream == 2)
            for offset in offsets
            for stream in range(3)
        ]
    if workload == "pointer_chase":
        lines = random.Random(11).sample(range((64 << 20) // LINE), blocks)
        return [
            Command(BUFFER + line * LINE, 8, after=index - 1 if index else None)
            for index, line in enumerate(lines)
        ]
    raise ValueError(f"unknown vector workload {workload}")


def configuration(
    reads: int,
    channels: int,
    stripe: int,
    latency: int,
    hit_rate: float,
    *,
    rate: int = REFERENCE_RATE,
) -> model.ModelConfig:
    """Hold the ID namespace and the independent channel queues above the grid."""
    return model.ModelConfig(
        l2_id_bits=8,
        axi_id_bits=8,
        cpu_axi_id_bits=9,
        axi_id_pool_size=256,
        ddr=model.DdrConfig(
            controller="interleaved",
            channels=channels,
            interleave_bytes=stripe,
            num_slots=128,
            id_bits=8,
            cycles_per_line=LINE // rate,
            latency_cycles=latency,
            write_latency_cycles=latency * 3 // 4,
            read_credits=reads,
            row_hit_rate=hit_rate,
            row_miss_cycles=ROW_MISS_CYCLES,
        ),
    )


def vector_configuration(
    cfg: model.ModelConfig, workload: str, lookup_cycles: int = CURRENT_LOOKUP_CYCLES
) -> model.ModelConfig:
    """Use the coherent home and a shared lookup for the sector feeder."""
    return replace(
        cfg,
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_lookup_interval_cycles=lookup_cycles,
        l2_prefetch_room_delay_cycles=None,
        l2_wb_slots=4,
        l2_prefetch=workload != "pointer_chase",
    )


@dataclass
class Window:
    """One measured window and its counters in the same cycle bracket."""

    cycles: int
    useful_bytes: int | None
    ddr: dict[str, Any]
    pressure: dict[str, int]


def transport(config: model.ModelConfig, lines: int = 4096) -> Window:
    """Offer sequential lines directly to AXI with 128 reusable fill IDs."""
    loop = model.EventLoop()
    soc = model.SocTopModel(config, loop)
    axi = model.AxiBridge(loop, soc, LINE, config.axi_id_bits, config.axi_id_pool_size)
    free = deque(range(TRANSPORT_OWNERS))
    offered = 0
    request = None

    def complete(slot: int, ok: bool) -> None:
        if not ok:
            raise RuntimeError("transport probe received a failed read")
        free.append(slot)

    deadline = lines * (config.ddr.latency_cycles + ROW_MISS_CYCLES + 16)
    while offered < lines or len(free) != TRANSPORT_OWNERS:
        if loop.cycle > deadline:
            raise RuntimeError("transport probe failed to drain")
        loop.run_ready()
        if offered < lines and free:
            slot = free[0]
            if request is None:
                request = model.Request(
                    config.soc.ddr_base + offered * LINE,
                    False,
                    "transport",
                    model.TransactionId("transport", "fill", slot, config.l2_id_bits),
                    lambda ok, slot=slot: complete(slot, ok),
                )
            if axi.submit(request):
                free.popleft()
                offered += 1
                request = None
        loop.cycle += 1
    result = soc.ddr.summary()
    assert result["stats"]["read_completed"] == lines
    return Window(loop.cycle, lines * LINE, result, {})


def prime_dirty_victims(home: model.CacheLevel, commands: list[Command]) -> None:
    """Represent dirty lines left by prior work in the destination sets."""
    sets = {home._set_and_tag(cmd.address)[1] for cmd in commands if cmd.write}
    prior_tag = 0xA000_0000 // (home.sets_count * home.line_bytes)
    for index in sets:
        home.sets[index] = [
            model.CacheLine(tag=prior_tag + way, valid=True, dirty=True)
            for way in range(home.ways)
        ]


def vector_home(
    config: model.ModelConfig,
    commands: list[Command],
    *,
    contexts: int = 2,
    sectors: int = 6,
    resident: bool = False,
    dirty_victims: bool = True,
    prefetch_budget: int = VECTOR_FILL_BUDGET,
    prefetch_interval: int = PREFETCH_INTERVAL,
) -> Window:
    """Drive the home with per-command dependencies and one posted store."""
    loop = model.EventLoop()
    memory = model.MemoryHierarchy(config, loop, coherent_home_type=VectorHome)
    home = memory.l2
    assert isinstance(home, VectorHome)
    prefetch = VectorPrefetcher(
        home, config, fill_budget=prefetch_budget, interval=prefetch_interval
    )
    home.vector_prefetch = prefetch
    if resident:
        for cmd in commands:
            for sector in range(0, cmd.size, SECTOR):
                prime_resident_line(home, cmd.address + sector)
    elif dirty_victims:
        prime_dirty_victims(home, commands)
    remaining: dict[int, int] = {}
    free_contexts = set(range(contexts))
    context_owner: dict[int, int] = {}
    retiring_contexts: set[int] = set()
    captured_stores: set[int] = set()
    posted_store: int | None = None
    posted_retiring = False
    posted_done = False
    sector_owners: Counter[int] = Counter()
    written_sectors: dict[int, set[int]] = defaultdict(set)
    finished: set[int] = set()
    pressure: Counter[str] = Counter()
    outstanding = cursor = offset = next_issue = next_writeback = 0
    allocated_slots: set[int] = set()
    allocation_slot = 0
    st_l_offset: int | None = None
    st_l_fwd_ready = False
    st_g_offset: int | None = None
    st_g_state = "empty"
    st_g_fwd_ready = False
    clock = config.l2_clock_cycles

    def complete(command: int, slot: int, sector_offset: int, ok: bool) -> None:
        nonlocal outstanding, posted_retiring
        if not ok:
            raise RuntimeError("vector sector request failed")
        outstanding -= 1
        allocated_slots.remove(slot)
        sector_owners[command] -= 1
        remaining[command] -= 1
        if not commands[command].write:
            written_sectors[command].add(sector_offset)
        if remaining[command] == 0:
            del remaining[command]
            del sector_owners[command]
            finished.add(command)
            if command == posted_store:
                # buf_valid_q cleared on this edge; the record now waits for
                # retirement arbitration and one Done cycle before rec_free.
                posted_retiring = True
            else:
                captured_stores.discard(command)
                retiring_contexts.add(command)

    def return_sector(
        command: int, slot: int, sector_offset: int, write: bool, ok: bool
    ) -> None:
        nonlocal next_writeback
        if write:
            # Store ack clears buf_valid_q on the posedge, freeing the slot
            # and clearing ctx/rec_slot_busy on the next clock edge.
            loop.after(clock, lambda: complete(command, slot, sector_offset, ok))
            return
        # WB_IDLE takes a buffered reply or bypasses the arriving beat.
        # WB_BEAT frees its slot; the following edge can allocate it.
        writeback = max(loop.cycle, next_writeback) + clock
        next_writeback = writeback + clock
        loop.at(writeback + clock, lambda: complete(command, slot, sector_offset, ok))

    def start(cmd: Command) -> None:
        nonlocal \
            next_issue, \
            st_l_offset, \
            st_l_fwd_ready, \
            st_g_offset, \
            st_g_state, \
            st_g_fwd_ready
        remaining[cursor] = math.ceil(cmd.size / SECTOR)
        slot = min(free_contexts)
        free_contexts.remove(slot)
        context_owner[cursor] = slot
        st_l_offset = None
        st_l_fwd_ready = False
        st_g_offset = None
        st_g_state = "empty"
        st_g_fwd_ready = False
        # vec_vmu.sv short_load requires an aligned retired 16- or 32-byte load
        # (1 clock to L). Other loads (including 8-byte pointers) traverse A, M,
        # L (3 clocks); stores enter L at +3 and use the L/G forwarding pipeline.
        short_load = (
            not cmd.write
            and cmd.size in (16, 32)
            and cmd.address % 16 == 0
            and (cmd.size == 16 or cmd.address % SECTOR == 0)
        )
        if cmd.write:
            st_l_offset = 0
            startup = 3
        elif short_load:
            startup = 1
        else:
            startup = 3
        next_issue = loop.cycle + startup * clock
        pressure["peak_vector_contexts"] = max(
            pressure["peak_vector_contexts"], len(context_owner)
        )

    def offer(cmd: Command, sector_offset: int) -> None:
        nonlocal outstanding, offset, cursor, next_issue
        address = cmd.address + sector_offset
        identity = (cursor, sector_offset)
        slot = allocation_slot
        request = model.Request(
            address,
            cmd.write,
            "dma",  # The hart line client uses the home's DMA-style service.
            identity,
            lambda ok: return_sector(identity[0], slot, sector_offset, cmd.write, ok),
            bytes_size=SECTOR,
        )
        allocated_slots.add(slot)
        home.offer_sector(request, slot)
        outstanding += 1
        sector_owners[cursor] += 1
        pressure["peak_vector_sectors"] = max(
            pressure["peak_vector_sectors"], outstanding
        )
        pressure["peak_command_sectors"] = max(
            pressure["peak_command_sectors"], sector_owners[cursor]
        )
        if not cmd.write:
            offset += SECTOR
            if offset >= cmd.size:
                cursor += 1
                offset = 0
            next_issue = loop.cycle + clock
        elif sector_offset + SECTOR >= cmd.size:
            captured_stores.add(cursor)
            cursor += 1
            offset = 0
            next_issue = loop.cycle + clock

    def select_next_slot() -> None:
        nonlocal allocation_slot
        preferred = (allocation_slot + 1) % sectors
        if preferred not in allocated_slots:
            allocation_slot = preferred
            return
        for candidate in range(sectors):
            if candidate not in allocated_slots:
                allocation_slot = candidate
                return
        allocation_slot = preferred

    deadline = len(commands) * (config.ddr.latency_cycles + 128) * 8
    run_ready = loop.run_ready
    pf_step = prefetch.step
    lc_step = home.step_line_client
    l1d_probes = memory.l1d.probes
    l1d_step = memory.l1d.step
    l1d_after = memory.l1d.step_after_loads
    l1d_obj = memory.l1d
    while (
        cursor < len(commands)
        or remaining
        or retiring_contexts
        or posted_retiring
        or posted_done
        or not loop.empty
    ):
        if loop.cycle > deadline:
            raise RuntimeError(
                f"vector-home probe drained {len(finished)}/{len(commands)} commands, "
                f"{memory.l2.occupancy()} at cycle {loop.cycle}"
            )
        run_ready()
        if l1d_probes:
            l1d_step()
        pf_step()
        payload_count = len(home.payloads)
        lc_step()
        # Sample rec_free before this edge's retirement/done updates so the
        # record cannot be reused on the same edge it leaves Done.
        rec_free_now = posted_store is None and not posted_done
        deferred = None
        if rec_free_now and captured_stores:
            eligible_def = [c for c in captured_stores if c in remaining]
            if eligible_def:
                deferred = min(eligible_def, key=context_owner.__getitem__)
        if loop.cycle % clock == 0:
            had_ctx_retire = False
            if retiring_contexts:
                had_ctx_retire = True
                retire_cmd = min(retiring_contexts, key=context_owner.__getitem__)
                retiring_contexts.remove(retire_cmd)
                captured_stores.discard(retire_cmd)
                ctx = context_owner.pop(retire_cmd)
                loop.after(clock, lambda c=ctx: free_contexts.add(c))
            if posted_done:
                posted_done = False
            elif posted_retiring and not had_ctx_retire:
                posted_retiring = False
                posted_store = None
                posted_done = True
        if cursor < len(commands) and loop.cycle >= next_issue:
            cmd = commands[cursor]
            # FORWARD=1 in vec_vmu.sv lets a dependent store allocate its
            # context concurrently and wait only per sector for VRF writeback.
            command_blocked = (
                cmd.after is not None and not cmd.write and cmd.after not in finished
            )
            if command_blocked:
                pressure["dependency"] += 1
            elif cursor not in context_owner:
                if free_contexts:
                    start(cmd)
                else:
                    pressure["vector_contexts"] += 1
            elif cmd.write:
                if loop.cycle % clock == 0:
                    l_pending = (
                        cmd.after is not None
                        and st_l_offset is not None
                        and st_l_offset not in written_sectors[cmd.after]
                    )
                    g_pending = (
                        cmd.after is not None
                        and st_g_offset is not None
                        and st_g_offset not in written_sectors[cmd.after]
                    )
                    # vec_vmu.sv:1644 guarantees slot and payload space were
                    # already free at l_handoff, so a captured sector in G
                    # allocates unconditionally on its g_last_cap edge.
                    g_alloc = st_g_state == "cap"
                    if g_alloc:
                        assert st_g_offset is not None
                        assert allocation_slot not in allocated_slots
                        assert payload_count < 2
                        offer(cmd, st_g_offset)
                        select_next_slot()
                    # vec_vmu.sv:729-735,1131-1133,1220-1254 gates l_handoff on
                    # slot and payload space sampled before this edge's client
                    # pop (payload_count + int(g_alloc) < 2 matches
                    # !pay_valid_q[!pay_wr_q]).
                    l_handoff = False
                    if st_l_offset is not None and (st_g_state == "empty" or g_alloc):
                        if allocation_slot in allocated_slots:
                            pressure["vector_sectors"] += 1
                            if not g_alloc and outstanding < sectors:
                                select_next_slot()
                        elif payload_count + int(g_alloc) >= 2:
                            pressure["home_input"] += 1
                        else:
                            l_handoff = True
                    # vec_vmu.sv:743: streaming VRF read only fires on g_last_cap.
                    l_stream_rd_fire = (
                        l_handoff and g_alloc and st_l_fwd_ready and not l_pending
                    )
                    if l_handoff:
                        st_g_offset = st_l_offset
                        if l_stream_rd_fire:
                            st_g_state = "cap"
                            st_g_fwd_ready = True
                        else:
                            st_g_state = "rd"
                            st_g_fwd_ready = not l_pending
                    elif g_alloc:
                        st_g_offset = None
                        st_g_state = "empty"
                    elif st_g_state == "rd":
                        if st_g_fwd_ready and not g_pending:
                            st_g_state = "cap"
                        else:
                            if g_pending:
                                pressure["dependency"] += 1
                            st_g_fwd_ready = not g_pending
                    if l_handoff:
                        assert st_l_offset is not None
                        nxt = st_l_offset + SECTOR
                        st_l_offset = nxt if nxt < cmd.size else None
                        st_l_fwd_ready = False
                    elif st_l_offset is not None:
                        st_l_fwd_ready = not l_pending
            elif allocation_slot in allocated_slots:
                pressure["vector_sectors"] += 1
                if outstanding < sectors:
                    select_next_slot()
                    next_issue = loop.cycle + clock
            elif payload_count == 2:
                pressure["home_input"] += 1
            else:
                offer(cmd, offset)
                select_next_slot()
        if rec_free_now and captured_stores:
            eligible_cap = [c for c in captured_stores if c in remaining]
            if deferred is not None or eligible_cap:
                # Deferred stores take priority over a fresh capture on this edge.
                # The move frees the context on the next edge while responses
                # retain their identities.
                posted_store = deferred if deferred is not None else min(eligible_cap)
                captured_stores.remove(posted_store)
                ctx = context_owner.pop(posted_store)
                loop.after(clock, lambda c=ctx: free_contexts.add(c))
                pressure["posted_stores"] += 1
                pressure["deferred_store_posts"] += deferred is not None
        if l1d_probes or l1d_obj._probe_local_turn:
            l1d_after()
        loop.cycle += 1
    summary = memory.summary()
    assert not any(memory.l1d.occupancy().values())
    assert len(finished) == len(commands) and outstanding == 0
    assert (
        not context_owner
        and not retiring_contexts
        and not captured_stores
        and posted_store is None
        and not posted_retiring
        and not posted_done
    )
    assert not home.early_responses and not home.release_responses
    assert not any(summary["l2"]["occupancy"].values()) and not home._home_live
    pressure["home_fills"] = summary["l2"]["stats"].get("mshr_backpressure", 0)
    pressure["home_writebacks"] = summary["l2"]["stats"].get(
        "writeback_backpressure", 0
    )
    pressure["prefetch_fills"] = summary["l2"]["stats"].get("prefetch_fills", 0)
    pressure["tag_lookups"] = home.stats["tag_lookups"]
    pressure["tag_hits"] = home.stats["hits"]
    pressure["same_set_bubbles"] = home.stats["same_set_bubbles"]
    return Window(
        loop.cycle, sum(cmd.size for cmd in commands), summary["ddr"], dict(pressure)
    )


def archived_cases() -> Iterable[
    tuple[str, Callable[[model.ModelConfig], dict[str, Any]]]
]:
    """Replay stored workload descriptions and the sealed copy instruction body."""
    results = PERF / "results"
    sweep = json.loads((results / "frost_perf_sweep.json").read_text())
    for run in sweep["runs"]:
        if run["config"] == "rtl_baseline":
            name = run["workload"]
            seed = run["result"]["seed"]
            yield (
                name,
                lambda cfg, name=name, seed=seed: model.run_workload(cfg, name, seed),
            )
    for kernel in model.KERNELS:
        geometry = (
            dict(l1d_bytes=4096, l2_bytes=4096) if kernel.startswith("ddr_mlp_") else {}
        )
        yield (
            kernel,
            lambda cfg, kernel=kernel, geometry=geometry: model.run_memory_kernel(
                replace(cfg, **geometry), kernel, scale_shift=5
            ),
        )
    archive = results / "memory_service_r6"
    stream = model.read_stream(archive / "copy_pair_instructions.jsonl.gz")
    reference = json.loads((archive / "instruction_reference.json").read_text())
    if (
        stream.sha256 != reference["instructions_sha256"]
        or len(stream.instructions) != reference["totals"]["retired"]
    ):
        raise ValueError("archived copy instructions differ from their reference")
    yield "captured_copy_pair", lambda cfg: model.run_instruction_stream(cfg, stream)
    reference = results / "vcu118_sync10i"
    vcu_config = model.load_config(reference / "model_config.json")
    measurements = json.loads((reference / "measurements.json").read_text())
    for point_record in measurements["points"]:
        kernel = point_record["kernel"]
        yield f"vcu118_{kernel}", partial(vcu118_body, base=vcu_config, name=kernel)


def vcu118_body(
    cfg: model.ModelConfig, *, base: model.ModelConfig, name: str
) -> dict[str, Any]:
    """Replay the stored Linux benchmark body with its cache preparation."""
    import board_calibration
    from board_workloads import KERNELS

    kernel = KERNELS[name]
    builder = model.ProgramBuilder()
    kernel.build(builder)
    measured = replace(
        base,
        l2_id_bits=cfg.l2_id_bits,
        axi_id_bits=cfg.axi_id_bits,
        cpu_axi_id_bits=cfg.cpu_axi_id_bits,
        axi_id_pool_size=cfg.axi_id_pool_size,
        ddr=cfg.ddr,
    )
    pipeline = board_calibration.MeasuredPipeline(measured, builder.ops, 0)
    if name != "l2_chase":
        board_calibration.precondition(pipeline, kernel.dirty)
    return pipeline.run(max_cycles=50_000_000)


def scalar_window(result: dict[str, Any]) -> Window:
    """Use the archived runner's retirement bracket for both traffic and time."""
    memory = result["memory"]
    pipe = result["pipeline"]["stats"]
    return Window(
        result["cycles"],
        None,
        memory["ddr"],
        {
            "scalar_lq": pipe.get("dispatch_stall_lq", 0),
            "scalar_sq": pipe.get("sq_full_cycles", 0),
            "scalar_rob": pipe.get("dispatch_stall_rob", 0),
            "scalar_l1d": memory["l1d"]["stats"].get("input_backpressure", 0),
            "home_fills": memory["l2"]["stats"].get("mshr_backpressure", 0),
            "home_writebacks": memory["l2"]["stats"].get("writeback_backpressure", 0),
            "prefetch_fills": memory["l2"]["stats"].get("prefetch_fills", 0),
        },
    )


@cache
def pin_peak() -> float:
    """Calculate payload peak at the archived reference's DDR-to-core ratio."""
    manifest = json.loads((PERF / "results/x3_copy_pair/manifest.json").read_text())
    return LINE * manifest["cpu_period_ps"] / (4 * manifest["ddr"]["tck_ps"])


POINT_COUNTERS = (
    "peak_vector_contexts",
    "peak_vector_sectors",
    "peak_command_sectors",
    "posted_stores",
    "deferred_store_posts",
    "vector_contexts",
    "vector_sectors",
    "dependency",
    "home_input",
    "home_fills",
    "home_writebacks",
    "prefetch_fills",
    "scalar_lq",
    "scalar_sq",
    "scalar_rob",
    "scalar_l1d",
)
CASE_FIELDS = (
    "profile",
    "workload",
    "vlen",
    "lmul",
    "lookup_cycles",
    "channels",
    "stripe_bytes",
    "channel_B_per_cycle",
    "read_hit_cycles",
    "assumed_row_hit_rate",
)
WINDOW_FIELDS = (
    "read_credits",
    "cycles",
    "useful_bytes",
    "read_beats",
    "write_beats",
    "channel_beats",
    "row_hits",
    "row_misses",
    "peak_reads_in_flight",
    "read_credit_stalls",
    "channel_queue_stalls",
    *POINT_COUNTERS,
)


def point(
    cfg: model.ModelConfig,
    window: Window,
    profile: str,
    workload: str,
    vlen: int | None,
    *,
    lmul: int | None = None,
) -> dict[str, Any]:
    """Record the geometry and observable counters for one run."""
    ddr = cfg.ddr
    counts = window.ddr["stats"]
    beats = [counts.get(kind + "_completed", 0) for kind in ("read", "write")]
    assert ddr.row_hit_rate is not None
    raw = dict(
        profile=profile,
        workload=workload,
        vlen=vlen,
        lmul=lmul,
        lookup_cycles=cfg.l2_lookup_interval_cycles if vlen is not None else None,
        channels=ddr.channels,
        stripe_bytes=ddr.interleave_bytes,
        channel_B_per_cycle=LINE // ddr.cycles_per_line,
        read_credits=ddr.read_credits,
        read_hit_cycles=ddr.latency_cycles,
        write_cycles=ddr.write_latency_cycles,
        assumed_row_hit_rate=ddr.row_hit_rate,
        row_hits=counts.get("assumed_row_hits", 0),
        row_misses=counts.get("assumed_row_misses", 0),
        cycles=window.cycles,
        read_beats=beats[0],
        write_beats=beats[1],
        channel_beats="/".join(
            str(ch.get("completed", 0)) for ch in window.ddr["channels"]
        ),
        useful_bytes=window.useful_bytes,
        peak_reads_in_flight=counts.get("max_pending_reads", 0),
        read_credit_stalls=counts.get("read_credit_backpressure", 0),
        channel_queue_stalls=counts.get("queue_backpressure", 0),
        **{counter: window.pressure.get(counter, 0) for counter in POINT_COUNTERS},
    )
    return with_rates(raw)


def with_rates(raw: dict[str, Any]) -> dict[str, Any]:
    """Derive bandwidth and compare the channel and shared-port ceilings."""
    cycles = raw["cycles"]
    read_rate = LINE * raw["read_beats"] / cycles
    write_rate = LINE * raw["write_beats"] / cycles
    beats = raw["read_beats"] + raw["write_beats"]
    traffic = LINE * beats / cycles
    channels = raw["channels"]
    peak = channels * raw["channel_B_per_cycle"]
    # The model has one response per direction per cycle.
    busiest_direction = max(raw["read_beats"], raw["write_beats"])
    port_peak = LINE * beats / busiest_direction if busiest_direction else LINE
    effective_peak = min(peak, port_peak)
    useful = raw["useful_bytes"]
    mean_latency = raw["read_hit_cycles"] + ROW_MISS_CYCLES * (
        1 - raw["assumed_row_hit_rate"]
    )
    result = dict(
        raw,
        useful_B_per_cycle=useful / cycles if useful is not None else None,
        read_B_per_cycle=read_rate,
        write_B_per_cycle=write_rate,
        ddr_B_per_cycle=traffic,
        model_peak_pct=100 * traffic / peak,
        effective_peak_pct=100 * traffic / effective_peak,
        pin_peak_pct=100 * traffic / (channels * pin_peak()),
        credit_estimate_at_peak=math.ceil(mean_latency * min(peak, LINE) / LINE),
        evidence=EVIDENCE,
    )
    result["first_limit"] = first_limit(result)
    return result


def first_limit(row: dict[str, Any]) -> str:
    """Name the first observed restriction using the counters at this point."""
    if row["workload"] in {
        "pointer_chase",
        "ddr_mlp_chase",
        "ddr_bench_chase",
        "vcu118_dram_chase",
        "vcu118_l2_chase",
    }:
        if row["peak_reads_in_flight"] == 1:
            return "address dependency"
        return "address dependency with prefetch"
    if row["model_peak_pct"] >= 100 * SATURATION:
        return "modeled channel service"
    if row["profile"] == "transport" and row["effective_peak_pct"] >= 100 * SATURATION:
        return "shared read port"
    if row["channel_queue_stalls"]:
        return "per-channel queue"
    if row["read_credit_stalls"]:
        return "shared read window"
    if row["profile"] == "transport":
        return "stripe/service scheduling"
    if row["profile"].startswith("vector"):
        active = (
            "dependency",
            "vector_contexts",
            "vector_sectors",
            "home_fills",
            "home_writebacks",
            "home_input",
        )
    else:
        active = (
            "scalar_lq",
            "scalar_sq",
            "scalar_rob",
            "scalar_l1d",
            "home_fills",
            "home_writebacks",
        )
    gate = max(active, key=lambda name: row.get(name, 0))
    return gate.replace("_", " ") if row.get(gate, 0) else "feeder issue/dependencies"


def knees(points: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    """Summarize the credit sweeps and retain the workload counter samples."""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in points:
        if row["profile"] in {"transport", "vector", "archive"}:
            groups[tuple(row[field] for field in CASE_FIELDS)].append(row)
    for case, rows in groups.items():
        rows.sort(key=lambda row: row["read_credits"])
        best = min(rows, key=lambda row: row["cycles"])
        # Every row in the group executes the same useful work. Compare cycles
        # rather than rewarding a variant for emitting more speculative traffic.
        knee = next(row for row in rows if row["cycles"] * SATURATION <= best["cycles"])
        at_peak = next(
            (row for row in rows if row["model_peak_pct"] >= 100 * SATURATION), None
        )
        at_effective_peak = next(
            (row for row in rows if row["effective_peak_pct"] >= 100 * SATURATION),
            None,
        )
        yield dict(
            zip(CASE_FIELDS, case, strict=True),
            knee_reads=knee["read_credits"],
            knee_at_sweep_end=(
                case[0] == "transport"
                and knee is rows[-1]
                and at_effective_peak is None
            ),
            channel_peak_reads=at_peak["read_credits"] if at_peak is not None else None,
            effective_peak_reads=(
                at_effective_peak["read_credits"]
                if at_effective_peak is not None
                else None
            ),
            knee_ddr_B_per_cycle=knee["ddr_B_per_cycle"],
            knee_model_peak_pct=knee["model_peak_pct"],
            knee_effective_peak_pct=knee["effective_peak_pct"],
            knee_pin_peak_pct=knee["pin_peak_pct"],
            knee_useful_B_per_cycle=knee["useful_B_per_cycle"],
            credit_estimate_at_peak=knee["credit_estimate_at_peak"],
            first_limit=knee["first_limit"],
            evidence=EVIDENCE,
            **{field: knee.get(field, 0) for field in WINDOW_FIELDS},
        )


def transport_witnesses(
    points: list[dict[str, Any]], transport_knees: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep the thresholds, their predecessors, the best run and the slice test."""

    def case(row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row[field] for field in CASE_FIELDS)

    summaries = {case(row): row for row in transport_knees}
    witnesses = []
    for key, entries in itertools.groupby(points, key=case):
        rows = list(entries)
        # The largest budget already supplies the best time when they tie.
        best = min(reversed(rows), key=lambda row: row["cycles"])
        needed = {best["read_credits"], rows[-1]["read_credits"]}
        summary = summaries[key]
        for name in ("knee_reads", "channel_peak_reads", "effective_peak_reads"):
            boundary = summary[name]
            if boundary is not None:
                needed.update((boundary - 1, boundary))
        if (
            summary["stripe_bytes"] == 64
            and summary["channel_B_per_cycle"] == REFERENCE_RATE
            and (summary["read_hit_cycles"], summary["assumed_row_hit_rate"]) == NOMINAL
        ):
            needed.update((8, 48))
        witnesses.extend(row for row in rows if row["read_credits"] in needed)
    assert list(knees(witnesses)) == transport_knees
    return witnesses


def write_table(
    path: Path, rows: Iterable[dict[str, Any]], *, omit: tuple[str, ...] = ()
) -> None:
    """Write deterministic CSV with a stable column order."""
    rows = iter(rows)
    first = next(rows)
    fields = [key for key in first if key not in omit]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        for row in itertools.chain((first,), rows):
            writer.writerow(
                {
                    key: f"{row[key]:.6f}" if isinstance(row[key], float) else row[key]
                    for key in fields
                }
            )


def transport_points(job: tuple[int, int, int, int, float]) -> list[dict[str, Any]]:
    """Run each integer credit budget through the synthetic transport."""
    channels, stripe, rate, latency, hit_rate = job
    upper = 64 if rate == REFERENCE_RATE else TRANSPORT_OWNERS
    results = []
    for reads in range(1, upper + 1):
        cfg = configuration(reads, channels, stripe, latency, hit_rate, rate=rate)
        results.append(
            point(cfg, transport(cfg), "transport", "sequential_lines", None)
        )
    return results


def vector_points(
    job: tuple[model.ModelConfig, int, int, str, bool],
) -> list[dict[str, Any]]:
    """Measure each lookup interval and its single-resource controls."""
    cfg, vlen, lmul, workload, controls = job
    commands = vector_commands(workload, vlen, lmul)
    results = []

    def record(
        home: model.ModelConfig,
        profile: str,
        *,
        contexts: int = 2,
        sectors: int = 6,
    ) -> dict[str, Any]:
        window = vector_home(home, commands, contexts=contexts, sectors=sectors)
        result = point(home, window, profile, workload, vlen, lmul=lmul)
        results.append(result)
        return result

    for lookup in LOOKUP_CYCLES:
        home = vector_configuration(cfg, workload, lookup)
        baseline = record(home, "vector")
        # Every outstanding DDR read owns a home fill, including prefetches.
        assert baseline["read_credits"] >= home.l2_mshrs
        assert not baseline["read_credit_stalls"]
        if controls:
            record(home, "vector_contexts8", contexts=8)
            record(home, "vector_sectors12", sectors=12)
            roomy = replace(home, ddr=replace(cfg.ddr, read_credits=64))
            record(replace(roomy, l2_mshrs=16), "vector_fills16")
            record(replace(roomy, l2_mshrs=64), "vector_fills64")
    if controls:
        fast = vector_configuration(cfg, workload, 1)
        record(fast, "vector_lookup1")
        expanded = replace(fast, l2_mshrs=64)
        record(expanded, "vector_lookup1_fills64_low_credits")
        record(
            replace(expanded, ddr=replace(cfg.ddr, read_credits=64)),
            "vector_lookup1_fills64",
        )
    return results


def scan_control_row(job: tuple[str, int, int, int]) -> dict[str, Any]:
    """Vary fills, prefetch budget/interval and resource controls on each scan."""
    workload, vlen, lmul, latency = job
    baseline = vector_configuration(
        configuration(8, 1, 64, latency, NOMINAL[1]), workload
    )
    reads16 = replace(baseline, ddr=replace(baseline.ddr, read_credits=16))
    reads48 = replace(baseline, ddr=replace(baseline.ddr, read_credits=48))
    fills12 = replace(reads16, l2_mshrs=12)
    fills16_r8 = replace(baseline, l2_mshrs=16)
    fills16_r16 = replace(reads16, l2_mshrs=16)
    fills16_r48 = replace(reads48, l2_mshrs=16)
    dual = replace(baseline, ddr=replace(baseline.ddr, channels=2))
    fills16_dual = replace(fills16_r16, ddr=replace(fills16_r16.ddr, channels=2))
    fast = replace(baseline, l2_lookup_interval_cycles=2)
    ideal = replace(baseline, l2_lookup_interval_cycles=1)
    fills16_fast = replace(fills16_r16, l2_lookup_interval_cycles=2)
    commands = vector_commands(workload, vlen, lmul)
    total_bytes = sum(command.size for command in commands)

    def rate(
        config: model.ModelConfig,
        *,
        contexts: int = 2,
        sectors: int = 6,
        budget: int = VECTOR_FILL_BUDGET,
        interval: int = PREFETCH_INTERVAL,
    ) -> float:
        window = vector_home(
            config,
            commands,
            contexts=contexts,
            sectors=sectors,
            prefetch_budget=budget,
            prefetch_interval=interval,
        )
        return total_bytes / window.cycles

    base = rate(baseline)

    def gain(
        config: model.ModelConfig,
        *,
        contexts: int = 2,
        sectors: int = 6,
        budget: int = VECTOR_FILL_BUDGET,
        interval: int = PREFETCH_INTERVAL,
    ) -> float:
        return 100 * (
            rate(
                config,
                contexts=contexts,
                sectors=sectors,
                budget=budget,
                interval=interval,
            )
            / base
            - 1
        )

    return dict(
        workload=workload,
        vlen=vlen,
        lmul=lmul,
        read_hit_cycles=latency,
        base_fills=8,
        base_prefetch_budget=VECTOR_FILL_BUDGET,
        base_prefetch_interval=PREFETCH_INTERVAL,
        base_useful_B_per_cycle=base,
        reads16_b6_i15_gain_pct=gain(reads16),
        reads48_b6_i15_gain_pct=gain(reads48),
        channels2_b6_i15_gain_pct=gain(dual),
        lookup2_b6_i15_gain_pct=gain(fast),
        lookup1_b6_i15_gain_pct=gain(ideal),
        contexts8_b6_i15_gain_pct=gain(baseline, contexts=8),
        sectors12_b6_i15_gain_pct=gain(baseline, sectors=12),
        f8_b9_i15_gain_pct=gain(baseline, budget=9, interval=15),
        f8_b12_i15_gain_pct=gain(baseline, budget=12, interval=15),
        f8_b6_i8_gain_pct=gain(baseline, budget=6, interval=8),
        f8_b8_i8_gain_pct=gain(baseline, budget=8, interval=8),
        f8_b9_i8_gain_pct=gain(baseline, budget=9, interval=8),
        f8_b12_i8_gain_pct=gain(baseline, budget=12, interval=8),
        f12_r16_b6_i15_gain_pct=gain(fills12, budget=6, interval=15),
        f12_r16_b9_i15_gain_pct=gain(fills12, budget=9, interval=15),
        f12_r16_b12_i15_gain_pct=gain(fills12, budget=12, interval=15),
        f12_r16_b6_i8_gain_pct=gain(fills12, budget=6, interval=8),
        f12_r16_b9_i8_gain_pct=gain(fills12, budget=9, interval=8),
        f12_r16_b12_i8_gain_pct=gain(fills12, budget=12, interval=8),
        f16_r8_b6_i15_gain_pct=gain(fills16_r8, budget=6, interval=15),
        f16_r16_b6_i15_gain_pct=gain(fills16_r16, budget=6, interval=15),
        f16_r16_b9_i15_gain_pct=gain(fills16_r16, budget=9, interval=15),
        f16_r16_b12_i15_gain_pct=gain(fills16_r16, budget=12, interval=15),
        f16_r16_b6_i8_gain_pct=gain(fills16_r16, budget=6, interval=8),
        f16_r16_b9_i8_gain_pct=gain(fills16_r16, budget=9, interval=8),
        f16_r16_b12_i8_gain_pct=gain(fills16_r16, budget=12, interval=8),
        f16_r48_b12_i15_gain_pct=gain(fills16_r48, budget=12, interval=15),
        f16_r48_b12_i8_gain_pct=gain(fills16_r48, budget=12, interval=8),
        f16_r16_b6_i15_lookup2_gain_pct=gain(fills16_fast, budget=6, interval=15),
        f16_r16_b12_i15_lookup2_gain_pct=gain(fills16_fast, budget=12, interval=15),
        f16_r16_b12_i8_lookup2_gain_pct=gain(fills16_fast, budget=12, interval=8),
        f16_r16_b12_i8_channels2_gain_pct=gain(fills16_dual, budget=12, interval=8),
        f16_r16_b12_i8_sectors12_gain_pct=gain(
            fills16_r16, sectors=12, budget=12, interval=8
        ),
    )


def sweep(args: argparse.Namespace) -> Iterable[dict[str, Any]]:
    """Cross the offered channel rates and run the hierarchy controls."""
    stripes = sorted(set(args.stripes))
    geometries = tuple(
        (channels, stripe)
        for channels in sorted(set(args.channels))
        for stripe in (stripes[:1] if channels == 1 else stripes)
    )
    first_read = min(args.reads)
    rates = sorted(set(args.rates))
    lmuls = sorted(set(args.lmuls), reverse=True)
    sensitivity = tuple(
        pair for pair in itertools.product(LATENCIES, ROW_HIT_RATES) if pair != NOMINAL
    )
    nominal = list(itertools.product(geometries, rates, (NOMINAL,)))
    varied = list(itertools.product(geometries, (REFERENCE_RATE,), sensitivity))
    if args.nominal or REFERENCE_RATE not in rates:
        varied = []

    if args.group in {"all", "transport", "vector"}:
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            if args.group != "vector":
                fitted = (
                    list(
                        itertools.product(
                            geometries,
                            (REFERENCE_RATE,),
                            ((latency, NOMINAL[1]) for latency in FITTED_LATENCIES),
                        )
                    )
                    if varied
                    else []
                )
                transport_jobs = [
                    (*geo, rate, *pair) for geo, rate, pair in nominal + varied + fitted
                ]
                for job, rows in zip(
                    transport_jobs,
                    pool.map(transport_points, transport_jobs),
                    strict=True,
                ):
                    yield from rows
                    print(
                        f"completed transport channels/stripe/rate/latency/hit={job}",
                        flush=True,
                    )
            if args.group != "transport":
                geometries_and_service = nominal + (
                    varied if args.workload_points else []
                )
                vector_jobs = []
                for geo, rate, pair in geometries_and_service:
                    cfg = configuration(first_read, *geo, *pair, rate=rate)
                    for vlen, lmul, workload in itertools.product(
                        VLENS, lmuls, WORKLOADS
                    ):
                        chase = workload == "pointer_chase"
                        if chase and lmul != lmuls[0]:
                            continue
                        controls = (
                            args.workload_points
                            and not chase
                            and rate == REFERENCE_RATE
                            and pair == NOMINAL
                        )
                        vector_jobs.append(
                            (cfg, vlen, 1 if chase else lmul, workload, controls)
                        )
                for count, rows in enumerate(
                    pool.map(vector_points, vector_jobs, chunksize=4), 1
                ):
                    yield from rows
                    if count % 100 == 0 or count == len(vector_jobs):
                        print(
                            f"completed {count}/{len(vector_jobs)} vector cases",
                            flush=True,
                        )

    if args.group in {"all", "archives"}:
        for name, execute in archived_cases():
            for channels, stripe in geometries:
                smallest = configuration(first_read, channels, stripe, *NOMINAL)
                archive = scalar_window(execute(smallest))
                # A larger cap follows the same schedule when the controller
                # accepted every read offer that made it past the other checks.
                assert not archive.ddr["stats"].get("read_credit_backpressure"), name
                yield point(smallest, archive, "archive", name, None)
            print(f"completed archive {name}", flush=True)


def main() -> None:
    """Run the grid and write point-by-point and saturation results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reads", nargs="+", choices=READS, type=int, default=READS)
    parser.add_argument(
        "--channels", nargs="+", choices=CHANNELS, type=int, default=CHANNELS
    )
    parser.add_argument(
        "--stripes", nargs="+", choices=STRIPES, type=int, default=STRIPES
    )
    parser.add_argument(
        "--rates", nargs="+", choices=CHANNEL_RATES, type=int, default=CHANNEL_RATES
    )
    parser.add_argument("--lmuls", nargs="+", choices=LMULS, type=int, default=LMULS)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=1)
    parser.add_argument(
        "--workload-points",
        action="store_true",
        help="also write the full point tables and run the workload controls",
    )
    parser.add_argument(
        "--nominal", action="store_true", help="omit latency and row sensitivity"
    )
    parser.add_argument(
        "--group",
        choices=("all", "transport", "vector", "archives", "scan-controls"),
        default="all",
    )
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.group == "scan-controls":
        delays = (
            (NOMINAL[0],)
            if args.nominal
            else (FITTED_LATENCIES[0], NOMINAL[0], FITTED_LATENCIES[1])
        )
        jobs = itertools.product(WORKLOADS[:6], VLENS, sorted(set(args.lmuls)), delays)
        with ProcessPoolExecutor(max_workers=args.jobs) as pool:
            write_table(
                args.out / "scan-controls.csv",
                pool.map(scan_control_row, jobs, chunksize=2),
            )
        return
    points = list(sweep(args))
    transport_rows = [row for row in points if row["profile"] == "transport"]
    if transport_rows:
        retained = transport_witnesses(transport_rows, list(knees(transport_rows)))
        write_table(args.out / "points-transport.csv", retained, omit=POINT_COUNTERS)
        if args.workload_points:
            write_table(
                args.out / "points-transport-full.csv",
                transport_rows,
                omit=POINT_COUNTERS,
            )
    summary = [
        row
        for row in points
        if row["profile"] == "transport"
        or (
            row["profile"] in {"vector", "archive"}
            and (row["read_hit_cycles"], row["assumed_row_hit_rate"]) == NOMINAL
            and (
                row["channel_B_per_cycle"] == REFERENCE_RATE
                or REFERENCE_RATE not in args.rates
            )
        )
    ]
    write_table(args.out / "knees.csv", knees(summary))
    if not args.workload_points:
        return
    tables: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in points:
        if row["profile"] == "transport":
            continue
        name = f"vlen{row['vlen']}" if row["vlen"] is not None else "archive"
        tables[name].append(dict(row, execution="executed"))
        if row["profile"] in {"vector", "archive"}:
            for reads in sorted(set(args.reads)):
                if reads != row["read_credits"]:
                    tables[name].append(
                        dict(
                            row,
                            read_credits=reads,
                            execution="read window did not bind",
                        )
                    )
    for name, rows in tables.items():
        write_table(args.out / f"points-{name}.csv", rows)


if __name__ == "__main__":
    main()
