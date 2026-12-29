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

"""Memory-controller service, backpressure, and transaction ownership tests."""

from dataclasses import replace
import csv
import json
from pathlib import Path
from typing import Any

import pytest

from test_perf_model import RESULTS, _load, model

FAST_PYTHON_WEIGHT = 127.0

read_sweep: Any = _load("tools/sweep_read_credits.py", "frost_read_sweep_test")
vector_memory: Any = _load("vector_memory.py", "frost_vector_memory_test")
RTL_VECTOR_MEMORY = RESULTS / "read_credits/vector_memory.json"


def advance(loop: Any, cycle: int) -> None:
    """Run every cycle through the requested cycle."""
    while loop.cycle <= cycle:
        loop.run_ready()
        loop.cycle += 1


def transaction(
    loop: Any,
    results: list[tuple[int, int, bool]],
    slot: int,
    address: int,
    write: bool = False,
) -> Any:
    """Build a transaction that records its identity and completion cycle."""
    return model.AxiTransaction(
        address=address,
        is_write=write,
        transaction_id=model.TransactionId("test", "fill", slot, 5),
        complete=lambda ok: results.append((slot, loop.cycle, ok)),
        source="test",
    )


@pytest.mark.parametrize(
    "channels,expected", [(1, [6, 10, 14, 18]), (2, [6, 7, 10, 11])]
)
def test_channel_interleave_and_bandwidth(channels: int, expected: list[int]) -> None:
    """Sequential lines use independent service intervals on distinct channels."""
    loop = model.EventLoop()
    config = model.DdrConfig(
        controller="interleaved", channels=channels, latency_cycles=6, cycles_per_line=4
    )
    controller = model.InterleavedDdrController(loop, config)
    results: list[tuple[int, int, bool]] = []
    for slot in range(4):
        assert controller.submit(transaction(loop, results, slot, 64 * slot))
        advance(loop, slot)
    advance(loop, 30)
    assert [cycle for _, cycle, _ in results] == expected
    assert all(ok for _, _, ok in results)
    assert controller.summary()["pending_reads"] == 0


def test_channel_queues_backpressure_independently() -> None:
    """A full channel leaves the other channel's queue available."""
    loop = model.EventLoop()
    controller = model.InterleavedDdrController(
        loop,
        model.DdrConfig(
            controller="interleaved",
            channels=2,
            interleave_bytes=128,
            num_slots=1,
            latency_cycles=30,
        ),
    )
    results: list[tuple[int, int, bool]] = []
    assert controller.submit(transaction(loop, results, 0, 0))
    assert not controller.submit(transaction(loop, results, 1, 64))
    assert controller.submit(transaction(loop, results, 1, 128))
    assert not controller.submit(transaction(loop, results, 0, 256))
    advance(loop, 35)
    assert {slot for slot, _, _ in results} == {0, 1}
    assert controller.submit(transaction(loop, results, 0, 256))


@pytest.mark.parametrize("channels", [1, 2])
def test_read_credits_span_channels_without_charging_writes(channels: int) -> None:
    """A full read window rejects a new read until a response releases credit."""
    loop = model.EventLoop()
    controller = model.InterleavedDdrController(
        loop,
        model.DdrConfig(
            controller="interleaved",
            channels=channels,
            num_slots=4,
            read_credits=2,
            latency_cycles=6,
            write_latency_cycles=2,
            row_hit_rate=1.0,
            row_miss_cycles=4,
        ),
    )
    results: list[tuple[int, int, bool]] = []
    assert controller.submit(transaction(loop, results, 0, 0))
    assert controller.submit(transaction(loop, results, 1, 64))
    assert controller.submit(transaction(loop, results, 3, 192, write=True))
    advance(loop, 4)
    assert results == [(3, 2, True)]
    assert not controller.submit(transaction(loop, results, 2, 128))
    assert controller.stats["assumed_row_hits"] == 2
    advance(loop, 6)
    assert controller.submit(transaction(loop, results, 2, 128))
    advance(loop, 20)
    assert [slot for slot, _, _ in results] == [3, 0, 1, 2]
    assert controller.stats["max_pending_reads"] == 2
    assert controller.stats["read_credit_backpressure"] == 1
    assert controller.summary()["pending_reads"] == 0


def test_row_sensitivity_delays_a_read_with_the_same_address() -> None:
    """A row miss adds latency to a read without altering the channel stripe."""
    cycles = []
    for hit_rate in (1.0, 0.0):
        loop = model.EventLoop()
        controller = model.InterleavedDdrController(
            loop,
            model.DdrConfig(
                controller="interleaved",
                channels=2,
                interleave_bytes=256,
                latency_cycles=6,
                row_hit_rate=hit_rate,
                row_miss_cycles=4,
            ),
        )
        results: list[tuple[int, int, bool]] = []
        assert controller.submit(transaction(loop, results, 0, 256))
        advance(loop, 12)
        cycles.append(results[0][1])
        assert controller.channel_stats[0]["completed"] == 0
        assert controller.channel_stats[1]["completed"] == 1
    assert cycles == [6, 10]


@pytest.mark.parametrize("vlen", [256, 512])
def test_read_sweep_cannot_speed_up_a_dependent_chase(vlen: int) -> None:
    """Independent channel queues leave the latency of one dependent chain intact."""
    workload = "pointer_chase"
    commands = read_sweep.vector_commands(workload, vlen)[:32]
    cycles = set()
    for reads, channels, stripe in ((8, 1, 64), (48, 2, 256)):
        cfg = read_sweep.configuration(reads, channels, stripe, *read_sweep.NOMINAL)
        window = read_sweep.vector_home(
            read_sweep.vector_configuration(cfg, workload), commands
        )
        cycles.add(window.cycles)
        assert window.ddr["stats"]["max_pending_reads"] == 1
        assert window.ddr["stats"]["read_completed"] == len(commands)
    assert len(cycles) == 1


def test_read_sweep_reproduces_the_stored_transport_grid_slice() -> None:
    """Run both channels at the endpoints of the shared read-window sweep."""
    with (RESULTS / "read_credits/points-transport.csv").open(newline="") as stream:
        stored = {
            (
                int(row["channel_B_per_cycle"]),
                int(row["read_credits"]),
                int(row["channels"]),
            ): row
            for row in csv.DictReader(stream)
            if row["profile"] == "transport"
            and row["stripe_bytes"] == "64"
            and row["read_hit_cycles"] == "80"
            and float(row["assumed_row_hit_rate"]) == 0.75
        }
    bandwidth = {}
    for rate, reads, channels in (
        (16, 8, 1),
        (16, 8, 2),
        (16, 48, 1),
        (16, 48, 2),
        (64, 128, 1),
        (64, 128, 2),
    ):
        cfg = read_sweep.configuration(
            reads, channels, 64, *read_sweep.NOMINAL, rate=rate
        )
        window = read_sweep.transport(cfg)
        point = read_sweep.point(cfg, window, "transport", "sequential_lines", None)
        recorded = stored[rate, reads, channels]
        assert point["cycles"] == int(recorded["cycles"])
        assert point["channel_beats"] == ("4096" if channels == 1 else "2048/2048")
        assert point["peak_reads_in_flight"] <= reads
        bandwidth[rate, reads, channels] = point["ddr_B_per_cycle"]
    assert bandwidth[16, 8, 2] == pytest.approx(bandwidth[16, 8, 1], rel=0.1)
    assert bandwidth[16, 48, 2] > 1.9 * bandwidth[16, 48, 1]
    assert bandwidth[64, 128, 2] == pytest.approx(bandwidth[64, 128, 1], rel=0.01)


def test_read_sweep_recomputes_the_stored_knees(tmp_path: Path) -> None:
    """Rebuild the report from exact integer-window points and workload counters."""
    folder = RESULTS / "read_credits"
    with (folder / "points-transport.csv").open(newline="") as stream:
        transport = list(csv.DictReader(stream))
    with (folder / "knees.csv").open(newline="") as stream:
        workload = [
            row for row in csv.DictReader(stream) if row["profile"] != "transport"
        ]

    points = []
    for row in transport + workload:
        raw: dict[str, int | float | str | None] = {}
        for key in (*read_sweep.CASE_FIELDS, *read_sweep.WINDOW_FIELDS):
            value = row.get(key, "0")
            if key in {"profile", "workload", "channel_beats"}:
                raw[key] = value
            elif key == "assumed_row_hit_rate":
                raw[key] = float(value)
            else:
                raw[key] = int(value) if value else None
        points.append(read_sweep.with_rates(raw))

    rebuilt = tmp_path / "knees.csv"
    read_sweep.write_table(rebuilt, read_sweep.knees(points))
    assert rebuilt.read_bytes() == (folder / "knees.csv").read_bytes()


def test_read_sweep_reproduces_a_large_group_feeder_row() -> None:
    """Check both issue gates on a Q4 scan whose loads can hold all six IDs."""
    with (RESULTS / "read_credits/knees.csv").open(newline="") as stream:
        expected = next(
            row
            for row in csv.DictReader(stream)
            if row["profile"] == "vector"
            and row["workload"] == "Q4_0_4streams"
            and row["vlen"] == "256"
            and row["lmul"] == "8"
            and row["channels"] == "1"
            and row["stripe_bytes"] == "64"
            and row["channel_B_per_cycle"] == "16"
            and row["lookup_cycles"] == "4"
        )
    workload = expected["workload"]
    cfg = read_sweep.configuration(8, 1, 64, *read_sweep.NOMINAL)
    home = read_sweep.vector_configuration(cfg, workload)
    assert home.l2_lookup_interval_cycles == 4
    commands = read_sweep.vector_commands(workload, vlen=256, lmul=8)
    window = read_sweep.vector_home(home, commands)
    point = read_sweep.point(home, window, "vector", workload, 256, lmul=8)
    assert point["peak_command_sectors"] == 6
    assert point["vector_contexts"] > 0 and point["vector_sectors"] > 0
    for field in (
        "cycles",
        "read_beats",
        "peak_reads_in_flight",
        "vector_contexts",
        "vector_sectors",
    ):
        assert point[field] == int(expected[field]), field


def _rtl_vector_config(fills: int, delay: int) -> Any:
    # The native RTL DDR endpoint (axi_behavioral_memory.sv) has a single R
    # register and legacy countdown that returns after delay + 1 cycles.
    cfg = read_sweep.configuration(fills, 1, 64, delay + 1, 1.0, rate=32)
    return replace(read_sweep.vector_configuration(cfg, "scan"), l2_mshrs=fills)


def _rtl_vector_spans(reference: dict[str, Any], vlen: int | None = None) -> list[Any]:
    width = (vlen or reference["vlen"]) // 8 * reference["lmul"]
    return [
        read_sweep.Command(0x8000_0000 + offset, width)
        for offset in range(0, reference["stream_bytes"], width)
    ]


def _rtl_store_spans(workload: str, vlen: int, lmul: int = 8) -> list[Any]:
    width = vlen // 8 * lmul
    base = 0x8000_0000
    dst = 0x8004_0000
    commands: list[Any] = []
    groups = 131_072 // width
    if workload == "copy_dep":
        for index in range(groups):
            commands.append(read_sweep.Command(base + index * width, width))
            commands.append(
                read_sweep.Command(dst + index * width, width, True, after=2 * index)
            )
    elif workload == "copy_indep":
        for index in range(groups):
            commands.append(read_sweep.Command(base + index * width, width))
            commands.append(read_sweep.Command(dst + index * width, width, True))
    elif workload == "mixed":
        for index in range(groups):
            commands.append(read_sweep.Command(base + (2 * index) * width, width))
            commands.append(read_sweep.Command(base + (2 * index + 1) * width, width))
            commands.append(read_sweep.Command(dst + index * width, width, True))
    else:
        raise ValueError(f"unknown store calibration workload {workload}")
    return commands


def test_vector_resident_stream_matches_rtl() -> None:
    """Preserve the same-set turnaround and the overlapping sectors."""
    reference = json.loads(RTL_VECTOR_MEMORY.read_text())
    size = reference["stream_bytes"]
    cycle_counts = set()
    for group, vlen in (("points", 256), ("vlen512_points", 512)):
        spans = _rtl_vector_spans(reference, vlen)
        points = reference[group]
        # Resident scans do not touch DDR; run one full scan per VLEN and check
        # fill/delay invariance on a short slice across every stored geometry.
        first = points[0]
        window = read_sweep.vector_home(
            _rtl_vector_config(first["fills"], first["ddr_latency_cycles"]),
            spans,
            resident=True,
            dirty_victims=False,
        )
        cycle_counts.add(window.cycles)
        slice_cycles = set()
        for point in points:
            fills, delay = point["fills"], point["ddr_latency_cycles"]
            rtl = point["resident"]
            assert size / window.cycles == pytest.approx(
                size / rtl["cycles"], rel=0.05
            ), (vlen, fills, delay)
            assert (
                window.pressure["tag_hits"] == rtl["vector_hits"] == rtl["sector_beats"]
            )
            assert window.pressure["tag_lookups"] == rtl["lookups"]
            assert window.pressure["peak_vector_contexts"] == rtl["peak_live_contexts"]
            assert (
                window.pressure["peak_vector_sectors"] == rtl["peak_live_sector_slots"]
            )
            assert not window.ddr["stats"].get("read_completed")
            slice_cycles.add(
                read_sweep.vector_home(
                    _rtl_vector_config(fills, delay),
                    spans[:64],
                    resident=True,
                    dirty_victims=False,
                ).cycles
            )
        assert len(slice_cycles) == 1
    assert len(cycle_counts) == 1


def test_vector_ddr_stream_matches_rtl() -> None:
    """Exercise the DDR delay and fill-count parameters independent of the hot path."""
    reference = json.loads(RTL_VECTOR_MEMORY.read_text())
    size = reference["stream_bytes"]
    cycles = {}
    for group, vlen in (("points", 256), ("vlen512_points", 512)):
        spans = _rtl_vector_spans(reference, vlen)
        for point in reference[group]:
            fills, delay = point["fills"], point["ddr_latency_cycles"]
            window = read_sweep.vector_home(
                _rtl_vector_config(fills, delay), spans, dirty_victims=False
            )
            assert size / window.cycles == pytest.approx(
                size / point["cold"]["cycles"], rel=0.05
            ), (vlen, fills, delay)
            assert window.ddr["stats"]["read_completed"] == pytest.approx(
                point["cold"]["ddr_reads"], rel=0.01
            )
            cycles[vlen, fills, delay] = window.cycles
    assert cycles[256, 8, 40] < cycles[256, 8, 80] < cycles[256, 8, 160]
    assert cycles[256, 4, 80] > cycles[256, 8, 80]
    assert cycles[256, 16, 80] == pytest.approx(cycles[256, 8, 80], rel=0.01)
    assert cycles[512, 8, 40] < cycles[512, 8, 80]


def test_vector_store_workloads_match_rtl() -> None:
    """Calibrate resident and cold copy_dep, copy_indep and mixed across VLEN and delay."""
    reference = json.loads(RTL_VECTOR_MEMORY.read_text())
    points = reference["store_points"]
    assert {
        (pt["workload"], pt["vlen"], pt["ddr_latency_cycles"]) for pt in points
    } == {
        (workload, vlen, delay)
        for workload in ("copy_dep", "copy_indep", "mixed")
        for vlen in (256, 512)
        for delay in (40, 80)
    }
    resident_cache: dict[tuple[str, int, int, int], Any] = {}
    resident_slice_cycles: dict[tuple[str, int, int, int], set[int]] = {}
    for point in points:
        workload = point["workload"]
        vlen, fills, delay = point["vlen"], point["fills"], point["ddr_latency_cycles"]
        lmul = point["lmul"]
        useful = point["useful_bytes"]
        cfg = _rtl_vector_config(fills, delay)
        commands = _rtl_store_spans(workload, vlen, lmul)
        key = (workload, vlen, lmul, fills)
        if key not in resident_cache:
            resident_cache[key] = read_sweep.vector_home(
                cfg, commands, resident=True, dirty_victims=False
            )
        resident_slice_cycles.setdefault(key, set()).add(
            read_sweep.vector_home(
                cfg, commands[:16], resident=True, dirty_victims=False
            ).cycles
        )
        res_rtl = point["resident"]
        res_win = resident_cache[key]
        assert useful / res_win.cycles == pytest.approx(
            useful / res_rtl["cycles"], rel=0.05
        ), (workload, vlen, delay, "resident")
        assert res_win.pressure["tag_lookups"] == res_rtl["lookups"]
        assert not res_win.ddr["stats"].get("read_completed")

        cold_rtl = point["cold"]
        cold_win = read_sweep.vector_home(
            cfg, commands, resident=False, dirty_victims=False
        )
        assert useful / cold_win.cycles == pytest.approx(
            useful / cold_rtl["cycles"], rel=0.05
        ), (workload, vlen, delay, "cold")
        assert cold_win.pressure["tag_lookups"] == pytest.approx(
            cold_rtl["lookups"], rel=0.05
        ), (workload, vlen, delay)
        assert cold_win.ddr["stats"]["read_completed"] == pytest.approx(
            cold_rtl["ddr_reads"], rel=0.01
        )
    assert all(len(cycles) == 1 for cycles in resident_slice_cycles.values())


def test_vector_store_holdouts_match_rtl() -> None:
    """Check stored LMUL 1, 2 and 4 holdouts with honest tolerances per regime."""
    reference = json.loads(RTL_VECTOR_MEMORY.read_text())
    holdouts = reference["holdout_points"]
    assert {
        (pt["workload"], pt["vlen"], pt["lmul"], pt["ddr_latency_cycles"])
        for pt in holdouts
    } == {
        (workload, 256, lmul, delay)
        for workload in ("copy_dep", "copy_indep", "mixed")
        for lmul, delay in ((1, 60), (2, 60), (4, 115))
    }
    for point in holdouts:
        workload = point["workload"]
        vlen, lmul = point["vlen"], point["lmul"]
        fills, delay = point["fills"], point["ddr_latency_cycles"]
        useful = point["useful_bytes"]
        cfg = _rtl_vector_config(fills, delay)
        commands = _rtl_store_spans(workload, vlen, lmul)
        for regime, is_resident in (("resident", True), ("cold", False)):
            rtl = point[regime]
            window = read_sweep.vector_home(
                cfg, commands, resident=is_resident, dirty_victims=False
            )
            if (
                (is_resident and lmul == 1 and workload in ("copy_indep", "mixed"))
                or (is_resident and lmul == 2 and workload == "copy_indep")
                or (not is_resident and lmul == 2 and workload == "mixed")
            ):
                # Ready-command feeder omits vec_head_mmu descriptor latency (+5.19..+8.38%).
                tol = 0.10
            else:
                tol = 0.05
            assert useful / window.cycles == pytest.approx(
                useful / rtl["cycles"], rel=tol
            ), (workload, vlen, lmul, delay, regime)
            if is_resident:
                assert abs(window.pressure["tag_lookups"] - rtl["lookups"]) <= 1
                assert not window.ddr["stats"].get("read_completed")
            else:
                assert window.pressure["tag_lookups"] == pytest.approx(
                    rtl["lookups"], rel=0.20
                ), (workload, vlen, lmul, delay)
                assert window.ddr["stats"]["read_completed"] == pytest.approx(
                    rtl["ddr_reads"], rel=0.01
                )


def test_vector_store_gather_waits_for_slot_before_handoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """vec_vmu.sv checks slot/payload space at handoff and streams only on g_last_cap."""
    offers: dict[Any, tuple[int, int]] = {}
    acks: dict[Any, int] = {}
    real_offer = read_sweep.VectorHome.offer_sector

    def track_offer(self: Any, request: Any, slot: int) -> None:
        offers[request.request_id] = (self.loop.cycle, slot)

        def record(ok: bool) -> None:
            acks[request.request_id] = self.loop.cycle
            request.complete(ok)

        real_offer(self, replace(request, complete=record), slot)

    monkeypatch.setattr(read_sweep.VectorHome, "offer_sector", track_offer)
    cfg = _rtl_vector_config(8, 80)
    clock = cfg.l2_clock_cycles
    read_sweep.vector_home(
        cfg,
        [read_sweep.Command(0x8000_0000, 256, write=True)],
        resident=True,
        dirty_victims=False,
    )
    # The first six sectors allocate at clocks 5, 6, 9, 10, 13 and 14.
    assert acks[(0, 0)] == 33 * clock
    assert offers[(0, 192)][0] - acks[(0, 0)] == 3 * clock
    assert [offers[(0, off)][0] for off in range(0, 192, 32)] == [
        t * clock for t in (5, 6, 9, 10, 13, 14)
    ]

    # Cold VLEN 256 LMUL 8 mixed at delay 80: whenever all six slots are full,
    # a waiting store sector cannot allocate until >= 3 clocks after the freeing ack.
    live_slots: set[int] = set()
    stalled_store_deltas: list[int] = []
    last_slot_free_ack: dict[int, int] = {}

    def track_mixed(self: Any, request: Any, slot: int) -> None:
        if request.is_write and slot in last_slot_free_ack:
            stalled_store_deltas.append(self.loop.cycle - last_slot_free_ack.pop(slot))
        live_slots.add(slot)

        def record(ok: bool) -> None:
            was_full = len(live_slots) == 6
            live_slots.remove(slot)
            if was_full and request.is_write:
                last_slot_free_ack[slot] = self.loop.cycle
            request.complete(ok)

        real_offer(self, replace(request, complete=record), slot)

    monkeypatch.setattr(read_sweep.VectorHome, "offer_sector", track_mixed)
    commands = _rtl_store_spans("mixed", 256, 8)[:48]
    read_sweep.vector_home(cfg, commands, resident=False, dirty_victims=False)
    assert stalled_store_deltas
    assert min(stalled_store_deltas) >= 3 * clock


def test_vector_line_client_emits_at_most_one_reply_per_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """coherence_dma_ingress has one response register and favors U over early reads."""
    reply_cycles: list[int] = []
    reply_is_write: dict[int, bool] = {}
    collision_cycles: list[int] = []
    real_offer = read_sweep.VectorHome.offer_sector
    real_step = read_sweep.VectorHome.step_line_client

    def track_offer(self: Any, request: Any, slot: int) -> None:
        def record(ok: bool) -> None:
            reply_cycles.append(self.loop.cycle)
            reply_is_write[self.loop.cycle] = request.is_write
            request.complete(ok)

        real_offer(self, replace(request, complete=record), slot)

    def track_step(self: Any) -> None:
        if (
            self.loop.cycle % self.clock_cycles == 0
            and self.release_responses
            and self.early_responses
        ):
            collision_cycles.append(self.loop.cycle)
        real_step(self)

    monkeypatch.setattr(read_sweep.VectorHome, "offer_sector", track_offer)
    monkeypatch.setattr(read_sweep.VectorHome, "step_line_client", track_step)
    cfg = _rtl_vector_config(8, 80)
    clock = cfg.l2_clock_cycles
    commands = _rtl_store_spans("mixed", 256, 8)[:48]
    read_sweep.vector_home(cfg, commands, resident=False, dirty_victims=False)
    assert len(reply_cycles) == len(set(reply_cycles))
    assert collision_cycles
    for cycle in collision_cycles:
        assert reply_is_write[cycle + clock] is True

    # Direct priority check: U write ack leaves at t+1 and early read waits until t+2.
    monkeypatch.undo()
    loop = model.EventLoop()
    memory = model.MemoryHierarchy(
        cfg, loop, coherent_home_type=vector_memory.VectorHome
    )
    home = memory.l2
    assert isinstance(home, vector_memory.VectorHome)
    delivered: list[tuple[str, int]] = []
    home.live_client_slots.add(0)
    home.release_responses.append(
        (lambda ok: delivered.append(("write", loop.cycle)), True, 0)
    )
    home.early_responses[1] = (lambda ok: delivered.append(("read", loop.cycle)), True)
    for _ in range(4):
        loop.run_ready()
        home.step_line_client()
        loop.cycle += 1
    assert delivered == [("write", clock), ("read", 2 * clock)]


def test_vector_short_load_and_prefetch_bounds() -> None:
    """Charge 3 clocks for 8-byte pointers and enforce zero-budget and DDR limits."""
    cfg = _rtl_vector_config(8, 80)
    base = read_sweep.BUFFER
    short32 = read_sweep.vector_home(
        cfg, [read_sweep.Command(base, 32)], resident=True, dirty_victims=False
    )
    short16 = read_sweep.vector_home(
        cfg, [read_sweep.Command(base, 16)], resident=True, dirty_victims=False
    )
    ptr8 = read_sweep.vector_home(
        cfg, [read_sweep.Command(base, 8)], resident=True, dirty_victims=False
    )
    assert short16.cycles == short32.cycles
    assert ptr8.cycles - short32.cycles == 2 * cfg.l2_clock_cycles

    # Zero fill_budget falls back to home.prefetch_room (coherence_prefetch_agent.sv).
    loop = model.EventLoop()
    memory = model.MemoryHierarchy(
        cfg, loop, coherent_home_type=vector_memory.VectorHome
    )
    home = memory.l2
    assert isinstance(home, vector_memory.VectorHome)
    pf0 = vector_memory.VectorPrefetcher(home, cfg, fill_budget=0, interval=15)
    page_lines = cfg.prefetch_page_bytes // cfg.l2_line_bytes
    start_line = cfg.soc.ddr_base // cfg.l2_line_bytes
    pf0.streams[0] = vector_memory.VectorStream(
        line=start_line + 1, confirmed=True, next_page_ok=True
    )
    pf0.next_load = 100  # Ignored when fill_budget == 0.
    assert pf0._load(0, False) is None  # prefetch_room_q is still 0 at reset.
    loop.cycle = cfg.l2_clock_cycles
    assert pf0._load(loop.cycle, False) is pf0.streams[0]

    # Crossing out of the final DDR page is forbidden.
    last_page_start = (
        cfg.soc.ddr_base + cfg.soc.ddr_bytes - cfg.prefetch_page_bytes
    ) // cfg.l2_line_bytes
    pf = vector_memory.VectorPrefetcher(home, cfg, fill_budget=6, interval=15)
    pf.observe(last_page_start + page_lines - 2)
    loop.cycle += cfg.l2_clock_cycles
    pf.step()
    pf.observe(last_page_start + page_lines - 1)
    loop.cycle += cfg.l2_clock_cycles
    pf.step()
    stream = pf.streams[0]
    assert stream is not None and stream.confirmed
    stream.page_history = 2
    assert not stream.next_page_ok
    assert pf._load(loop.cycle, False) is None

    # Accesses outside the cached DDR window are ignored by the trainer.
    pf_oob = vector_memory.VectorPrefetcher(home, cfg, fill_budget=6, interval=15)
    oob_line = (cfg.soc.ddr_base + cfg.soc.ddr_bytes) // cfg.l2_line_bytes
    pf_oob.observe(oob_line)
    loop.cycle += cfg.l2_clock_cycles
    pf_oob.step()
    pf_oob.observe(oob_line + 1)
    loop.cycle += cfg.l2_clock_cycles
    pf_oob.step()
    assert all(entry is None for entry in pf_oob.streams)
    assert pf_oob._load(loop.cycle, False) is None


def test_vector_memory_capture_revision_requires_uniform_known_commit() -> None:
    """Collector emits rtl_revision only when every row records the same known commit."""
    capture: Any = _load(
        "tools/capture_vector_memory.py", "frost_capture_vector_memory_test"
    )
    assert capture._common_rtl_revision([]) is None
    assert (
        capture._common_rtl_revision(
            [
                {"provenance": {"git_commit": "a" * 40}},
                {"provenance": {"git_commit": "b" * 40}},
            ]
        )
        is None
    )
    assert capture._common_rtl_revision([{"workload": "copy_dep"}] * 9) is None
    assert (
        capture._common_rtl_revision(
            [{"provenance": {"git_commit": "a" * 40}}] * 7
            + [{"workload": "copy_dep"}] * 21
        )
        is None
    )
    assert capture._common_rtl_revision([{"provenance": {"git_commit": None}}]) is None
    assert (
        capture._common_rtl_revision([{"provenance": {"git_commit": "a" * 40}}] * 3)
        == "a" * 40
    )


def test_scalar_dependent_load_matches_rtl() -> None:
    """GetS can forward a cold line directly without replaying a DMARead."""
    reference = json.loads(RTL_VECTOR_MEMORY.read_text())
    for group in ("points", "vlen512_points"):
        for point in reference[group]:
            cfg = _rtl_vector_config(point["fills"], point["ddr_latency_cycles"])
            hot = vector_memory.gets_latency(cfg, resident=True)
            cold = vector_memory.gets_latency(cfg, resident=False)
            rtl_hot = point["resident_chain"]["d_to_g_cycles"]
            rtl_cold = point["cold_chain"]["d_to_g_cycles"]
            assert hot == pytest.approx(rtl_hot, rel=0.05)
            assert cold == pytest.approx(rtl_cold, rel=0.05)
            assert cold - hot == pytest.approx(rtl_cold - rtl_hot, rel=0.05)
            chain_penalty = (
                point["cold_chain"]["cycles"] - point["resident_chain"]["cycles"]
            ) / reference["chase_loads"]
            assert cold - hot == pytest.approx(chain_penalty, rel=0.05)


def test_vector_prefetch_budget_and_interval_controls() -> None:
    """Scaling fills needs matching prefetch budget and shorter interval to unlock gains."""
    cfg8 = read_sweep.vector_configuration(
        read_sweep.configuration(8, 1, 64, *read_sweep.NOMINAL), "Q4_0_4streams"
    )
    cfg16 = replace(
        read_sweep.vector_configuration(
            read_sweep.configuration(16, 1, 64, *read_sweep.NOMINAL), "Q4_0_4streams"
        ),
        l2_mshrs=16,
    )
    commands = read_sweep.vector_commands("Q4_0_4streams", vlen=256, lmul=8)
    base = read_sweep.vector_home(
        cfg8, commands, prefetch_budget=6, prefetch_interval=15
    )
    f16_b6 = read_sweep.vector_home(
        cfg16, commands, prefetch_budget=6, prefetch_interval=15
    )
    f16_b12 = read_sweep.vector_home(
        cfg16, commands, prefetch_budget=12, prefetch_interval=15
    )
    f16_b12_i8 = read_sweep.vector_home(
        cfg16, commands, prefetch_budget=12, prefetch_interval=8
    )
    assert f16_b12_i8.cycles < f16_b12.cycles < f16_b6.cycles < base.cycles
    # Budget 12 unlocks >20% over baseline; interval 8 adds another large step.
    assert base.cycles / f16_b12.cycles - 1 > 0.20
    assert base.cycles / f16_b12_i8.cycles - 1 > 0.35

    with (RESULTS / "read_credits/scan-controls.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 108
    match = next(
        row
        for row in rows
        if row["workload"] == "Q4_0_4streams"
        and row["vlen"] == "256"
        and row["lmul"] == "8"
        and row["read_hit_cycles"] == "80"
    )
    assert int(match["base_fills"]) == 8
    assert int(match["base_prefetch_budget"]) == 6
    assert int(match["base_prefetch_interval"]) == 15
    assert float(match["f16_r16_b12_i15_gain_pct"]) == pytest.approx(
        100 * (base.cycles / f16_b12.cycles - 1), abs=1e-4
    )
    assert float(match["f16_r16_b12_i8_gain_pct"]) == pytest.approx(
        100 * (base.cycles / f16_b12_i8.cycles - 1), abs=1e-4
    )


@pytest.mark.parametrize("resident", [False, True])
def test_vector_lookup_spacing_changes_throughput(resident: bool) -> None:
    """A faster or slower issue interval must affect both stream regimes."""
    reference = json.loads(RTL_VECTOR_MEMORY.read_text())
    spans = _rtl_vector_spans(reference)[:64]
    base = _rtl_vector_config(8, 80)
    faster, baseline, slower = [
        read_sweep.vector_home(
            replace(base, l2_lookup_interval_cycles=interval), spans, resident=resident
        ).cycles
        for interval in (2, 4, 8)
    ]
    assert faster < baseline < slower


@pytest.mark.parametrize("lookup_cycles", [4, 5])
def test_vector_store_posts_before_acknowledgment(
    monkeypatch: pytest.MonkeyPatch, lookup_cycles: int
) -> None:
    """A captured store releases its slot while its sector and dependency stay live."""
    u_cycles: dict[Any, int] = {}
    ack_cycles: dict[Any, int] = {}
    offer_cycles: dict[Any, int] = {}
    real_offer = read_sweep.VectorHome.offer_sector
    real_release = read_sweep.VectorHome.release_request

    def track_offer(self: Any, request: Any, slot: int) -> None:
        offer_cycles[request.request_id] = self.loop.cycle

        def record(ok: bool) -> None:
            if request.is_write:
                ack_cycles[request.request_id] = self.loop.cycle
            request.complete(ok)

        real_offer(self, replace(request, complete=record), slot)

    def track_release(self: Any, identity: Any) -> None:
        state = self._dma_service.get(identity)
        if state is not None and state["is_write"]:
            u_cycles[identity] = self.loop.cycle
        real_release(self, identity)

    monkeypatch.setattr(read_sweep.VectorHome, "offer_sector", track_offer)
    monkeypatch.setattr(read_sweep.VectorHome, "release_request", track_release)
    cfg = read_sweep.configuration(8, 1, 64, *read_sweep.NOMINAL)
    home = replace(
        read_sweep.vector_configuration(cfg, "copy"),
        l2_lookup_interval_cycles=lookup_cycles,
    )
    clock = home.l2_clock_cycles
    base = read_sweep.BUFFER
    commands = [
        read_sweep.Command(base, 32, write=True),
        read_sweep.Command(base + 64, 32, write=True),
        read_sweep.Command(base + 128, 32, after=0),
    ]
    window = read_sweep.vector_home(home, commands, contexts=1, sectors=2)
    assert window.pressure["peak_vector_contexts"] == 1
    assert window.pressure["peak_vector_sectors"] == 2
    assert window.pressure["posted_stores"] == 2
    assert window.pressure["deferred_store_posts"] == 1
    assert window.pressure["dependency"] > 0
    # Separate home U -> VMU ack check: each write acknowledges one clock after U.
    assert set(ack_cycles) == set(u_cycles) == {(0, 0), (1, 0)}
    for ident in ack_cycles:
        assert ack_cycles[ident] - u_cycles[ident] == clock
    # After store 0's final ack A: rec_enter_done at A+1, rec_done_q at A+2
    # (blocking same-edge reuse), deferred move of store 1 at A+3, context free
    # at A+4, and short load 2 offers its sector at A+5.
    assert offer_cycles[(2, 0)] - ack_cycles[(0, 0)] == 5 * clock

    u_cycles.clear()
    ack_cycles.clear()
    offer_cycles.clear()
    stream = [read_sweep.Command(base + 64 * i, 32, write=True) for i in range(4)]
    held = read_sweep.vector_home(home, stream, contexts=2, sectors=4)
    assert held.pressure["posted_stores"] == 3
    assert set(ack_cycles) == set(u_cycles) == {(i, 0) for i in range(4)}
    for ident in ack_cycles:
        assert ack_cycles[ident] - u_cycles[ident] == clock
    # Store 3 waits for store 1's deferred move at A0+3 -> context free at A0+4
    # -> 5-clock store startup -> first sector offered at A0+9.
    assert offer_cycles[(3, 0)] - ack_cycles[(0, 0)] == 9 * clock


def test_read_sweep_fields_preserve_the_lookahead_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The full archived configuration keeps its DDR fields and null values."""
    monkeypatch.syspath_prepend(str(RESULTS.parent / "tools"))
    lookahead = _load("tools/lookahead_validation.py", "frost_lookahead_schema_test")
    stored = json.loads(
        (RESULTS / "memory_service_r6/model_validation.json").read_text(
            encoding="utf-8"
        )
    )
    for latency in (80, 160):
        existing = stored["configurations"][str(latency)]["ddr"]
        record = model.configuration_record(
            lookahead.config(latency), include_defaults=True
        )
        assert record["ddr"] == existing


def test_shared_return_port_serializes_reads() -> None:
    """Two ready channels deliver at most one read response per cycle."""
    loop = model.EventLoop()
    controller = model.InterleavedDdrController(
        loop, model.DdrConfig(controller="interleaved", channels=2, latency_cycles=3)
    )
    results: list[tuple[int, int, bool]] = []
    for slot in range(2):
        assert controller.submit(transaction(loop, results, slot, slot * 64))
    advance(loop, 5)
    assert results == [(0, 3, True), (1, 4, True)]


@pytest.mark.parametrize(
    "reorder,expected", [(False, [(0, 8), (1, 9)]), (True, [(1, 2), (0, 8)])]
)
def test_channel_reordering(reorder: bool, expected: list[tuple[int, int]]) -> None:
    """Only the reorder setting allows a ready younger read past an older read."""
    loop = model.EventLoop()
    controller = model.InterleavedDdrController(
        loop, model.DdrConfig(controller="interleaved", reorder=reorder)
    )
    delays = iter([8, 2])
    controller._latency._sample_latency = lambda: next(delays)
    results: list[tuple[int, int, bool]] = []
    for slot in range(2):
        assert controller.submit(transaction(loop, results, slot, slot * 64))
    advance(loop, 10)
    assert [(slot, cycle) for slot, cycle, _ in results] == expected


def test_reads_and_writes_share_channel_bandwidth() -> None:
    """Read and write completions consume the same physical-channel service rate."""
    loop = model.EventLoop()
    controller = model.InterleavedDdrController(
        loop,
        model.DdrConfig(controller="interleaved", latency_cycles=3, cycles_per_line=4),
    )
    results: list[tuple[int, int, bool]] = []
    assert controller.submit(transaction(loop, results, 0, 0))
    assert controller.submit(transaction(loop, results, 1, 64, write=True))
    advance(loop, 10)
    assert results == [(0, 3, True), (1, 7, True)]


@pytest.mark.parametrize(
    "reorder,write,expected",
    [
        (False, False, [(0, 8), (1, 9)]),
        (True, False, [(1, 2), (0, 8)]),
        (False, True, [(1, 2), (0, 8)]),
    ],
)
def test_behavioral_reschedules_earlier_response(
    reorder: bool, write: bool, expected: list[tuple[int, int]]
) -> None:
    """A pending read cannot delay a ready write or a permitted reordered read."""
    loop = model.EventLoop()
    controller = model.SingleChannelDdrController(
        loop, model.DdrConfig(reorder=reorder)
    )
    delays = iter([8, 1])
    controller._sample_latency = lambda: next(delays)
    results: list[tuple[int, int, bool]] = []
    assert controller.submit(transaction(loop, results, 0, 0))
    advance(loop, 0)
    assert controller.submit(transaction(loop, results, 1, 64, write))
    advance(loop, 12)
    assert [(slot, cycle) for slot, cycle, _ in results] == expected
    assert controller.summary()["stats"]["completed"] == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"channels": 0},
        {"num_slots": 0},
        {"cycles_per_line": 0},
        {"interleave_bytes": 96},
        {"interleave_bytes": 0},
        {"controller": "behavioral", "channels": 2},
        {"controller": "behavioral", "read_credits": 8},
        {"read_credits": 0},
        {"read_credits": 48},
        {"read_credits": 8.5},
        {"row_hit_rate": 0.75},
        {"row_hit_rate": 1.1, "row_miss_cycles": 8},
        {"row_hit_rate": 0.75, "row_miss_cycles": 0.5},
    ],
)
def test_invalid_channel_settings(changes: dict[str, Any]) -> None:
    """Invalid queue, interleave, and service settings fail before simulation."""
    with pytest.raises(ValueError):
        replace(model.DdrConfig(controller="interleaved"), **changes).validate()


class HeldSoc:
    """Hold transactions until a test supplies an out-of-order response."""

    def __init__(self) -> None:
        """Create an accepting endpoint with no transactions."""
        self.transactions: list[Any] = []
        self.ready = True

    def submit_axi(self, tx: Any) -> bool:
        """Accept and record a transaction only while ready."""
        if self.ready:
            self.transactions.append(tx)
        return self.ready


def test_axi_pool_ownership_and_out_of_order_release() -> None:
    """Only a matching response releases its ID and the shared pool entry."""
    loop = model.EventLoop()
    soc = HeldSoc()
    bridge = model.AxiBridge(loop, soc, 64, 6, 2)
    completed: list[tuple[int, bool]] = []

    def request(slot: int, write: bool = False) -> Any:
        return model.Request(
            slot * 64,
            write,
            "test",
            model.TransactionId("l2", "writeback" if write else "fill", slot, 5),
            lambda ok: completed.append((slot, ok)),
        )

    assert bridge.submit(request(7))
    loop.cycle += 1
    assert bridge.submit(request(3, True))
    assert [tx.axi_id for tx in soc.transactions] == [7, 19]
    loop.cycle += 1
    assert not bridge.submit(request(0))
    assert not bridge.submit(request(7))
    soc.transactions[1].complete(False)
    assert completed == [(3, False)]
    assert bridge.submit(request(0))
    assert soc.transactions[2].axi_id == 0
    assert bridge.inflight.keys() == {7, 0}
    soc.transactions[0].complete(True)
    soc.transactions[2].complete(True)
    assert not bridge.inflight
    with pytest.raises(RuntimeError, match="owner"):
        soc.transactions[0].complete(True)


def test_axi_rejected_request_does_not_own_an_id() -> None:
    """Downstream backpressure leaves the ID pool available for a retry."""
    loop = model.EventLoop()
    soc = HeldSoc()
    bridge = model.AxiBridge(loop, soc, 64, 5, 1)
    req = model.Request(
        0, False, "test", model.TransactionId("l2", "fill", 0, 5), lambda ok: None
    )
    soc.ready = False
    assert not bridge.submit(req)
    assert not bridge.inflight
    soc.ready = True
    assert bridge.submit(req)


def test_explicit_zero_axi_id_is_preserved() -> None:
    """An explicit zero is distinct from an unspecified AXI ID."""
    tx = model.AxiTransaction(
        0,
        False,
        model.TransactionId("l2", "fill", 7, 5),
        lambda ok: None,
        "test",
        axi_id=0,
    )
    assert tx.axi_id == 0


def test_axi_width_and_pool_are_independent_of_cache_slots() -> None:
    """The wire width covers internal IDs while a separate pool limits concurrency."""
    cfg = replace(model.ModelConfig(), axi_id_pool_size=1)
    cfg.validate()
    cfg = replace(
        cfg, axi_id_bits=6, cpu_axi_id_bits=7, ddr=replace(cfg.ddr, id_bits=6)
    )
    cfg.validate()
    with pytest.raises(ValueError, match="truncation"):
        replace(cfg, l2_id_bits=7).validate()
    with pytest.raises(ValueError, match="pool"):
        replace(cfg, axi_id_pool_size=65).validate()
    with pytest.raises(ValueError, match="slots"):
        replace(cfg, l2_mshrs=32).validate()
    replace(cfg, l2_mshrs=32, l2_id_bits=6).validate()


def test_axi_pool_limit_changes_memory_stress_cycles() -> None:
    """A one-entry pool serializes misses despite spare L2 miss slots."""
    baseline = model.run_workload(model.ModelConfig(), "memory_stress", 11)
    limited = model.run_workload(
        replace(model.ModelConfig(), axi_id_pool_size=1), "memory_stress", 11
    )
    assert limited["cycles"] > baseline["cycles"]
    assert limited["memory"]["axi"]["max_inflight"] == 1
    assert limited["memory"]["axi"]["id_pool_backpressure"] > 0


def test_early_load_wakeup_only_advances_memory_consumers() -> None:
    """The load token bypasses MEM_RS registration without changing ALU dependencies."""
    for kind in ("load", "alu"):
        builder = model.ProgramBuilder()
        dependency: tuple[int, ...] = ()
        for index in range(32):
            load = builder.emit("load", 0x80002000, 0x80400000 + index * 64, dependency)
            dependency = (
                (load,)
                if kind == "load"
                else (builder.emit("alu", 0x80002004, depends_on=(load,)),)
            )
        cycles = []
        for enabled in (False, True):
            config = replace(
                model.ModelConfig(), early_load_wakeup=enabled, l2_prefetch=False
            )
            pipeline = model.FrostPipeline(config, builder.ops)
            pipeline.fetch_state[pipeline._fetch_line(0x80002000)] = "ready"
            # Resident L1D lines: a miss's installation would hold the
            # controller past the dependent load's wakeup.
            l1d = pipeline.memory.l1d
            for op in builder.ops:
                if op.kind == "load":
                    _, set_index, tag = l1d._set_and_tag(op.data_address)
                    l1d._ways(set_index)[0].valid = True
                    l1d._ways(set_index)[0].tag = tag
            cycles.append(pipeline.run()["cycles"])
        if kind == "load":
            assert cycles[0] - cycles[1] == 31
        else:
            assert cycles[0] == cycles[1]


@pytest.mark.parametrize(
    "registered,fault,expected",
    [(0, False, True), (1, False, True), (2, False, False), (0, True, False)],
)
def test_early_load_requires_a_free_registered_lane(
    registered: int, fault: bool, expected: bool
) -> None:
    """A fault or two occupied registered lanes prevents early token injection."""
    producer = model.RobEntry(model.MicroOp(0, "load", 0, 0), 0, fault=fault)
    consumer = model.RobEntry(model.MicroOp(1, "load", 0, 64, (0,)), 0)
    pipeline = model.FrostPipeline(model.ModelConfig(), [])
    pipeline._registered_cdb_count = registered
    pipeline.mem_rs_in_use = 1
    pipeline.completions = [producer]
    pipeline._drain_cdb()
    assert pipeline._deps_ready(consumer) == expected
    pipeline.loop.cycle += 1
    pipeline._drain_cdb()
    assert pipeline._deps_ready(consumer)


def cache_for_replacement(bimodal: bool = False) -> Any:
    """Create one four-way set whose lower level holds fills pending."""
    loop = model.EventLoop()

    class Lower:
        def submit(self, request: Any) -> bool:
            return True

    return model.CacheLevel(
        "test",
        loop,
        Lower(),
        256,
        64,
        4,
        4,
        2,
        2,
        1,
        1,
        1,
        1,
        4,
        bimodal_insert=bimodal,
    )


def test_tree_plru_and_reserved_subtrees() -> None:
    """The victim walk visits all four ways and avoids reserved subtrees."""
    cache = cache_for_replacement()
    for index, line in enumerate(cache._ways(0)):
        line.valid, line.tag = True, index
    for expected in [0, 2, 1, 3, 0]:
        assert cache._victim(0) == expected
        cache._touch(0, expected)
    cache.plru[0] = 0
    for index in range(4):
        assert cache._victim(0) == index
        cache._ways(0)[index].reserved_by = index
    assert cache._victim(0) is None
    cache._ways(0)[2].reserved_by = None
    assert cache._victim(0) == 2


def test_cache_response_latency_preserves_one_per_cycle_bandwidth() -> None:
    """Consecutive hits preserve lookup latency and the pipelined response rate."""
    cache = cache_for_replacement()
    cache.response_cycles = 3
    line = cache._ways(0)[0]
    line.valid, line.tag = True, 0
    completed: list[int] = []
    for slot in range(4):
        request = model.Request(
            0,
            False,
            "test",
            model.TransactionId("test", "fill", slot, 4),
            lambda ok: completed.append(cache.loop.cycle),
        )
        assert cache.submit(request)
        advance(cache.loop, slot)
    advance(cache.loop, 10)
    assert completed == [5, 6, 7, 8]


def test_bimodal_lfsr_advances_with_cycles_and_only_gates_allocations() -> None:
    """The RTL seed touches allocation at cycle 154 but not at cycle 153."""
    cache = cache_for_replacement(True)
    cache.loop.cycle = 153
    cache._touch(0, 0, allocation=True)
    assert cache.plru.get(0, 0) == 0
    cache.loop.cycle = 154
    cache._touch(0, 0, allocation=True)
    assert cache._insert_lfsr == 0xDCA0
    assert cache.plru[0] == 3
    cache.loop.cycle = 155
    cache._touch(0, 3, allocation=True)
    assert cache.plru[0] == 3
    cache._touch(0, 3)
    assert cache.plru[0] == 2


def test_bimodal_changes_conflict_workload() -> None:
    """Insertion policy changes misses when five lines compete for four ways."""
    builder = model.ProgramBuilder()
    dependency: tuple[int, ...] = ()
    for index in range(100):
        dependency = (
            builder.emit(
                "load", 0x80002000, 0x80600000 + (index % 5) * 32768, dependency
            ),
        )
    results = []
    for bimodal in (False, True):
        config = replace(
            model.ModelConfig(),
            l0_cache_depth=0,
            l2_prefetch=False,
            l1d_bimodal_insert=bimodal,
        )
        results.append(model.FrostPipeline(config, builder.ops).run())
    assert results[0]["cycles"] != results[1]["cycles"]
    assert (
        results[0]["memory"]["l1d"]["stats"]["misses"]
        != results[1]["memory"]["l1d"]["stats"]["misses"]
    )


def test_read_stream_confirms_on_three_adjacent_misses_within_its_page() -> None:
    """The look-ahead cursor runs up to eight sectors past the frontier, in the page."""
    stream = model.ReadStream(8, 4096, 32)
    assert stream.demand(0x1000, True)
    stream.demand(0x1020, True)
    assert stream.consume() is None
    stream.demand(0x1040, True)
    assert [stream.consume() for _ in range(9)] == [
        0x1000 + 32 * sector for sector in range(3, 11)
    ] + [None]
    stream.demand(0x1060, False)
    assert stream.consume() == 0x1000 + 32 * 11
    edge = model.ReadStream(8, 4096, 32)
    for sector in range(124, 127):
        edge.demand(0x2000 + 32 * sector, True)
    assert edge.consume() == 0x2000 + 32 * 127
    assert edge.consume() is None
    assert edge.demand(0x5000, True)
    assert not edge.confirmed


class HeldLower:
    """Accept every request and keep it until a test completes it."""

    def __init__(self) -> None:
        """Hold no requests."""
        self.requests: list[Any] = []

    def submit(self, request: Any) -> bool:
        """Accept and record a request."""
        self.requests.append(request)
        return True


def coherent_l1d(**changes: Any) -> tuple[Any, Any, HeldLower]:
    """Build a coherent L1D, with its loop, in front of a holding lower level."""
    loop = model.EventLoop()
    lower = HeldLower()
    config = replace(model.ModelConfig(), **changes)
    return model.CoherentL1d(loop, lower, config), loop, lower


def load(address: int, done: list[int] | None = None, ident: int = 0) -> Any:
    """Return a demand load that records its completion cycle in done."""
    return model.Request(
        address,
        False,
        "l1d",
        ident,
        lambda ok: done.append(address) if done is not None else None,
        bytes_size=8,
    )


def idle(l1d: Any, loop: Any) -> None:
    """Advance the loop until the L1D's controller is idle."""
    while loop.cycle < l1d.busy_until:
        loop.run_ready()
        loop.cycle += 1
    loop.run_ready()


@pytest.mark.parametrize("slots,expected", [(2, [7, 6]), (4, [7, 6, 5, 4])])
def test_look_ahead_takes_the_highest_endpoints_and_demand_the_lowest(
    slots: int, expected: list[int]
) -> None:
    """Demand misses take endpoints from 1 up; hints fill the top slots only."""
    l1d, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_lookahead_slots=slots, l1d_lookahead_hints=True
    )
    for sector in range(3):
        idle(l1d, loop)
        assert l1d.submit(load(0x8000_0000 + 32 * sector, ident=sector))
    assert sorted(status.slot for status in l1d.mshrs.values()) == [1, 2, 3]
    for _ in range(slots + 2):
        idle(l1d, loop)
        l1d.step_after_loads()
    hints = [
        status.slot
        for status in l1d.mshrs.values()
        if status.primary.source == "l1d_lookahead"
    ]
    assert hints == expected
    assert l1d.stats["lookahead_issued"] == slots


def test_controller_serves_one_lookup_at_a_time() -> None:
    """A read hit holds the controller through its tag and data reads."""
    l1d, loop, _lower = coherent_l1d(l1d_hit_path=False)
    line = l1d._ways(0)[0]
    line.valid, line.tag = True, 0x8000_0000 // 32 // l1d.sets_count
    done: list[int] = []
    assert l1d.submit(load(0x8000_0000, done))
    assert not l1d.submit(load(0x8000_0008, done, 1))
    assert l1d.busy_until == l1d.lookup_cycles + l1d.data_cycles == 6


def test_recall_controller_buffers_reads_while_serializing_hits() -> None:
    """Opt-in recall controller continues read capture while serializing hits."""
    l1d, loop, _lower = coherent_l1d(l1d_hit_path=False, l1d_recall_controller=True)
    line = l1d._ways(0)[0]
    line.valid, line.tag = True, 0x8000_0000 // 32 // l1d.sets_count
    done: list[int] = []
    assert l1d.submit(load(0x8000_0000, done))
    # Only one arrival is accepted on an edge, even with a free controller.
    assert not l1d.submit(load(0x8000_0008, done, 1))
    tick_l1d(l1d, loop, 1)
    assert l1d.busy_until == 1 + l1d.lookup_cycles + l1d.data_cycles == 7
    assert l1d.submit(load(0x8000_0008, done, 1))
    tick_l1d(l1d, loop, 15)
    assert done == [0x8000_0000, 0x8000_0008]
    assert l1d.stats["controller_busy_cycles"] == 12


def tick_l1d(l1d: Any, loop: Any, stop: int) -> None:
    """Drive both L1D paths and the stream detector through stop, inclusive."""
    while loop.cycle <= stop:
        loop.run_ready()
        l1d.step()
        l1d.service_replays()
        l1d.step_after_loads()
        loop.cycle += 1


def warm_l1d(l1d: Any, address: int) -> None:
    """Install a clean sector without warming the CPU's L0."""
    _, index, tag = l1d._set_and_tag(address)
    way = l1d._victim(index)
    assert way is not None
    line = l1d._ways(index)[way]
    line.valid, line.tag = True, tag


@pytest.mark.parametrize("lanes,span", [(1, 4599), (2, 2296), (4, 1146)])
def test_cached_load_chains_match_rtl_launch_spans(lanes: int, span: int) -> None:
    """512 warm L1D loads, with L0 aliases, match the measured RTL launch windows."""

    class LaunchPipeline(model.FrostPipeline):
        def _issue(self) -> None:
            old = {entry.op.op_id for entry in self.rob if entry.rs_issued}
            super()._issue()
            launches.extend(
                self.loop.cycle
                for entry in self.rob
                if entry.rs_issued and entry.op.op_id not in old
            )

    builder = model.ProgramBuilder()
    for index in range(512):
        lane, node = index % lanes, index // lanes % 16
        builder.emit(
            "load",
            4 * index,
            0x8000_0000 + 4096 * node + 8 * lane,
            (index - lanes,) if index >= lanes else (),
        )
    config = replace(model.ModelConfig(), l0_cache_depth=512, l2_mshrs=8)
    pipeline = LaunchPipeline(config, builder.ops)
    launches: list[int] = []
    for op in builder.ops:
        pipeline.fetch_state[pipeline._fetch_line(op.fetch_address)] = "ready"
        if (
            pipeline.memory.l1d._find(
                *pipeline.memory.l1d._set_and_tag(op.data_address)[1:]
            )
            is None
        ):
            warm_l1d(pipeline.memory.l1d, op.data_address)
    result = pipeline.run()
    assert launches[-1] - launches[0] == span
    assert result["memory"]["l1d"]["stats"]["hit_path_hits"] == 512


def test_hit_path_answers_under_a_miss_and_shadows_only_the_selected_read() -> None:
    """Hits overlap a controller miss; its shadow has no data read or second answer."""
    l1d, loop, lower = coherent_l1d(l1d_lookahead_slots=0)
    address = 0x8000_0000
    warm_l1d(l1d, address)
    answers: list[tuple[int, int, bool]] = []
    for ident in range(4):
        request = model.Request(
            address,
            False,
            "l1d",
            ident,
            lambda ok, ident=ident: answers.append((ident, loop.cycle, ok)),
        )
        assert l1d.submit(request)
        tick_l1d(l1d, loop, ident)
    tick_l1d(l1d, loop, 12)
    assert answers == [(ident, ident + 6, True) for ident in range(4)]
    assert l1d.stats["shadow_lookups"] == 2
    assert l1d.stats["controller_busy_cycles"] == 2 * l1d.lookup_cycles
    assert l1d.stats["hits"] == l1d.stats["hit_path_hits"] == 4
    assert not lower.requests and not l1d.reads

    # A miss occupies the controller, but another set's hit port still runs.
    miss = 0x8000_1000
    assert l1d.submit(load(miss, ident=10))
    tick_l1d(l1d, loop, 14)
    assert miss // 32 in l1d.mshrs
    arrival = loop.cycle
    assert l1d.submit(
        model.Request(
            address,
            False,
            "l1d",
            11,
            lambda ok: answers.append((11, loop.cycle, ok)),
        )
    )
    tick_l1d(l1d, loop, arrival + 6)
    assert answers[-1] == (11, arrival + 6, True)
    assert l1d.stats["misses"] == 1


def test_shadow_miss_acquires_once_and_attached_load_replays_after_fill() -> None:
    """Both misses follow the controller; an attached read gets no second hit offer."""
    l1d, loop, lower = coherent_l1d(l1d_lookahead_slots=0)
    done: list[int] = []
    assert l1d.submit(load(0x8000_0000, done, 1))
    tick_l1d(l1d, loop, 1)
    assert l1d.submit(load(0x8000_0008, done, 2))
    tick_l1d(l1d, loop, 12)
    assert l1d.stats["misses"] == 1 and l1d.stats["mshr_merges"] == 1
    assert len(lower.requests) == 1 and not done
    lower.requests[0].complete(True)
    tick_l1d(l1d, loop, 40)
    assert sorted(done) == [0x8000_0000, 0x8000_0008]
    assert l1d.stats["hit_path_hits"] == 0
    assert l1d.stats["hit_path_offers"] == 2
    assert not l1d.reads and not l1d._used_mshr_slots


def test_stage_three_selection_shadows_a_hit_and_keeps_its_snapshot() -> None:
    """A late controller selection cannot answer twice or lose a sampled hit."""
    l1d, loop, lower = coherent_l1d(l1d_lookahead_slots=0)
    address = 0x8000_0000
    warm_l1d(l1d, address)
    done: list[int] = []
    l1d.busy_until = 3
    assert l1d.submit(load(address, done))
    tick_l1d(l1d, loop, 1)
    # A later array change does not revoke a hit from the stage-1 image.
    l1d._ways(0)[0].valid = False
    tick_l1d(l1d, loop, 16)
    assert done == [address]
    assert l1d.stats["shadow_skips"] == 1
    assert not lower.requests


def test_tags_only_hit_after_a_path_miss_needs_a_later_data_lookup() -> None:
    """If only the shadow sees an installation, it cannot return absent data."""
    l1d, loop, _lower = coherent_l1d(l1d_lookahead_slots=0)
    address = 0x8000_0000
    done: list[int] = []
    assert l1d.submit(load(address, done))
    advance(loop, 1)  # the hit port samples an absent sector
    loop.cycle = 1
    warm_l1d(l1d, address)  # tags become resident before the controller lookup
    l1d.service_replays()
    assert l1d.busy_until == 5 and not done
    tick_l1d(l1d, loop, 8)
    assert not done
    tick_l1d(l1d, loop, 16)
    assert done == [address] and l1d.stats["hits"] == 1
    assert not l1d.stats["hit_path_hits"]


def test_read_slot_credit_is_held_until_the_response() -> None:
    """Accepted misses consume finite read slots while endpoints await grants."""
    l1d, loop, _lower = coherent_l1d(l1d_read_slots=2, l1d_lookahead_slots=0)
    assert l1d.submit(load(0x8000_0000, ident=1))
    tick_l1d(l1d, loop, 0)
    assert l1d.submit(load(0x8000_1000, ident=2))
    tick_l1d(l1d, loop, 12)
    assert len(l1d.reads) == 2
    assert not l1d.submit(load(0x8000_2000, ident=3))


def test_hit_port_sees_a_fill_before_the_controller_finishes_update_wait() -> None:
    """A grant's tag copy is visible on the cycle after its write edge."""
    l1d, loop, lower = coherent_l1d(l1d_lookahead_slots=0)
    address = 0x8000_0000
    assert l1d.submit(load(address, ident=1))
    tick_l1d(l1d, loop, 5)
    lower.requests[0].complete(True)
    tick_l1d(l1d, loop, 9)  # grant selects at 6, writes its image at 10
    done: list[int] = []
    assert l1d.submit(
        model.Request(
            address,
            False,
            "l1d",
            2,
            lambda ok: done.append(loop.cycle),
        )
    )
    tick_l1d(l1d, loop, 20)
    assert done == [16]
    assert l1d.stats["hit_path_hits"] == 1
    assert l1d.stats["misses"] == 1


def test_hit_port_refuses_a_bank_claim_and_a_same_set_update() -> None:
    """A refused one-shot offer falls back to a normal data lookup."""
    for collision in ("claim", "update", "store", "writeback"):
        l1d, loop, _lower = coherent_l1d(l1d_lookahead_slots=0)
        address = 0x8000_0000
        warm_l1d(l1d, address)
        if collision == "claim":
            l1d._array_claim_cycle = 1
        elif collision == "update":
            l1d._array_update = (1, 2, l1d._set_and_tag(address)[1])
        elif collision == "store":
            l1d.push_store(address)
        else:
            l1d._wb_lines[0] = address // 32
        answers: list[int] = []
        assert l1d.submit(load(address, answers))
        # Run the offer before clearing its blocker, then allow fallback.
        advance(loop, 1)
        l1d.records.clear()
        l1d._wb_lines.clear()
        tick_l1d(l1d, loop, 12)
        assert answers == [address]
        assert l1d.stats["hit_path_refused"] == 1
        assert not l1d.stats["hit_path_hits"]
        assert l1d.stats["controller_busy_cycles"] == 6


def test_hit_reports_advance_only_a_confirmed_stream_and_yield_to_demands() -> None:
    """The two-entry second input drops overflow and never confirms a stream."""
    l1d, loop, _lower = coherent_l1d()
    stream = l1d.stream
    stream.demand(0x8000_0000, True)
    stream.demand(0x8000_0020, True)
    l1d._hit_reports.append(0x8000_0040 // 32)
    l1d._train_path_hits()
    assert not stream.confirmed and stream.frontier == 1
    stream.demand(0x8000_0040, True)
    assert stream.confirmed
    l1d._hit_reports.extend([0x8000_0060 // 32, 0x8000_0080 // 32])
    l1d._demand_report_cycle = loop.cycle
    l1d._new_hit_report = 0x8000_00A0 // 32
    l1d._train_path_hits()
    assert l1d.stats["hit_path_stream_drops"] == 1
    assert stream.frontier == 2
    loop.cycle += 1
    l1d._train_path_hits()
    assert stream.frontier == 3
    loop.cycle += 1
    l1d._train_path_hits()
    assert stream.frontier == 4


def test_controller_replacement_write_drops_a_concurrent_hit_port_touch() -> None:
    """The single replacement write port gives an array hit priority in every set."""
    l1d, loop, _lower = coherent_l1d(l1d_lookahead_slots=0)
    controller_address, path_address = 0x8000_0000, 0x8000_0020
    warm_l1d(l1d, controller_address)
    warm_l1d(l1d, path_address)
    assert l1d._read(load(controller_address, ident=1), True)
    assert l1d.submit(load(path_address, ident=2))
    tick_l1d(l1d, loop, 12)
    assert l1d.stats["hit_path_touch_drops"] == 1
    assert l1d.plru.get(1, 0) == 0


def test_controller_touch_follows_an_earlier_hit_port_touch() -> None:
    """Controller selection does not move its tag-result touch ahead of a hit."""
    l1d, loop, _lower = coherent_l1d(l1d_lookahead_slots=0)
    base = 0x8000_0000
    tag = l1d._set_and_tag(base)[2]
    for way, line in enumerate(l1d._ways(0)):
        line.valid, line.dirty, line.tag = True, True, tag + way
    loop.cycle = 5
    assert l1d.submit(load(base + 2 * l1d.sets_count * 32, ident=1))
    advance(loop, 5)
    loop.run_ready()
    l1d.push_store(base)
    l1d.step()  # store selects at 6 and touches way 0 at 9
    tick_l1d(l1d, loop, 14)  # hit port touches way 2 at 8
    assert l1d.plru[0] == 7
    assert l1d._victim(0) == 3


def test_fallback_hit_reports_when_its_data_arrives_after_queued_hits() -> None:
    """A controller hit reports after its data read, preserving stream input order."""
    l1d, loop, _lower = coherent_l1d()
    address = 0x8000_0000
    for sector in range(3):
        l1d.stream.demand(address + 32 * sector, True)
    warm_l1d(l1d, address + 128)
    assert l1d._read(load(address + 128), True)
    loop.after(3, lambda: setattr(l1d, "_new_hit_report", (address + 96) // 32))
    while loop.cycle <= 6:
        loop.run_ready()
        l1d._train_path_hits()
        loop.cycle += 1
    assert l1d.stream.frontier == 4


def test_store_records_combine_by_sector_and_install_at_the_head() -> None:
    """The youngest unsealed record combines; credit counts records, not stores."""
    l1d, loop, lower = coherent_l1d()
    for offset in range(0, 32, 8):
        l1d.push_store(0x8000_0000 + offset)
    for record in range(1, 4):
        l1d.push_store(0x8000_0000 + 64 * record)
    assert len(l1d.records) == 4 and l1d.records[0].contributors == 4
    assert not l1d.store_ready()
    l1d.step()
    assert l1d.records[0].sealed and l1d.records[0].status.slot == 0
    idle(l1d, loop)
    l1d.step_after_loads()
    lent = [record.status.slot for record in l1d.records if record.status]
    assert lent == [0, 1] and l1d.borrowed == 1


def test_home_prefetch_confirms_on_two_lines_and_keeps_its_reserve() -> None:
    """Two consecutive lines start a stream; a prefetch never takes a reserved fill."""
    pipeline = model.FrostPipeline(replace(model.ModelConfig(), l2_mshrs=8), [])
    memory, loop = pipeline.memory, pipeline.loop
    prefetcher = memory.prefetcher
    for line in (0x0200_0000, 0x0200_0001):
        prefetcher.observe(line)
    advance(loop, 40)
    issued = {status.line_address for status in memory.l2.mshrs.values()}
    assert issued == {0x0200_0002 + index for index in range(len(issued))}
    assert len(issued) <= memory.l2.mshr_count - prefetcher.reserve
    assert prefetcher.stats["streams_allocated"] == 1


def test_mem_rs_frees_at_issue_and_stores_retire_before_their_write() -> None:
    """Loads and stores leave MEM_RS when they issue; stores commit before the L1D writes."""
    builder = model.ProgramBuilder()
    for index in range(8):
        builder.emit("load", 0x80002000, 0x80400000 + 4096 * index)
    builder.emit("store", 0x80002004, 0x80800000)
    cycles = []
    for entries in (2, 8):
        config = replace(model.ModelConfig(), mem_rs_entries=entries, l2_prefetch=False)
        pipeline = model.FrostPipeline(config, builder.ops)
        pipeline.fetch_state[pipeline._fetch_line(0x80002000)] = "ready"
        result = pipeline.run()
        cycles.append(result["cycles"])
        assert result["pipeline"]["max_occupancy"]["mem_rs"] <= entries
        # The store has committed while its write still waits to drain.
        assert pipeline.committed_stores or pipeline.memory.l1d.records
    # The loads' misses overlap although two entries hold their issue.
    assert cycles[0] - cycles[1] <= 8


def test_controller_read_slots_use_circular_order_without_a_hit_port() -> None:
    """Slot order can revisit an older sector and replace a confirmed stream."""
    l1d, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    base = 0x80000000
    l1d.busy_until = 8
    for sector in range(3):
        assert l1d.submit(load(base + 32 * sector, ident=sector))
        tick_l1d(l1d, loop, sector)
    assert [read.slot for read in l1d.reads.values()] == [0, 1, 2]
    l1d._read_cursor = 1
    reports: list[int] = []
    report = l1d._report_demand

    def observe(address: int, miss: bool) -> None:
        reports.append(address)
        report(address, miss)

    l1d._report_demand = observe
    tick_l1d(l1d, loop, 24)
    assert reports == [base + 32, base + 64, base]
    assert not l1d.stream.confirmed
    assert l1d.stats["lookahead_issued"] == 0


def test_hint_conflicts_are_sampled_while_the_controller_is_busy() -> None:
    """A conflicting cursor is consumed and discarded before Idle selection."""
    l1d, loop, lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    base = 0x80000000
    for sector in range(3):
        l1d.stream.demand(base + 32 * sector, True)
    l1d.records.append(model.StoreRecord((base + 96) // 32))
    l1d.busy_until = 20
    tick_l1d(l1d, loop, 0)
    assert l1d.hint == base + 96 and not l1d._hint_checked
    tick_l1d(l1d, loop, 1)
    assert l1d._hint_checked and not l1d._hint_eligible
    tick_l1d(l1d, loop, 2)
    assert l1d.hint is None and l1d.stats["lookahead_conflicts"] == 1
    l1d.records.clear()
    tick_l1d(l1d, loop, 28)
    assert lower.requests[0].address == base + 128
    assert all(request.address != base + 96 for request in lower.requests)


def test_hint_check_waits_for_the_prior_hint_and_a_selection_edge() -> None:
    """A buffered next hint cannot check during Acquire or select on its check."""
    l1d, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    base = 0x80000000
    for sector in range(3):
        l1d.stream.demand(base + 32 * sector, True)
    tick_l1d(l1d, loop, 8)
    assert l1d.hint == base + 128 and not l1d._hint_checked
    assert l1d.stats["lookahead_lookups"] == 1
    tick_l1d(l1d, loop, 9)
    assert l1d._hint_checked and l1d.stats["lookahead_lookups"] == 1
    tick_l1d(l1d, loop, 10)
    assert l1d.stats["lookahead_lookups"] == 2


def test_hint_endpoint_choice_survives_a_later_release() -> None:
    """Acquire uses the endpoint chosen in LookupWait even if a higher one frees."""
    l1d, loop, _lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    base = 0x80000000
    l1d._used_mshr_slots.add(7)
    for sector in range(3):
        l1d.stream.demand(base + 32 * sector, True)
    tick_l1d(l1d, loop, 7)
    l1d._used_mshr_slots.remove(7)
    tick_l1d(l1d, loop, 8)
    assert l1d.mshrs[(base + 96) // 32].slot == 6


@pytest.mark.parametrize("arrival,decision", [(3, 7), (7, 8)])
def test_hint_lookup_rechecks_new_store_ownership(arrival: int, decision: int) -> None:
    """A store sampled before LookupWait or Acquire suppresses the hint."""
    l1d, loop, lower = coherent_l1d(
        l1d_hit_path=False, l1d_recall_controller=True, l1d_lookahead_hints=True
    )
    base = 0x80000000
    for sector in range(3):
        l1d.stream.demand(base + 32 * sector, True)
    tick_l1d(l1d, loop, 1)
    assert l1d.stats["lookahead_lookups"] == 0
    tick_l1d(l1d, loop, 2)
    assert l1d.stats["lookahead_lookups"] == 1
    tick_l1d(l1d, loop, arrival - 1)
    l1d.push_store(base + 96)
    # Stop at the hint decision, before the head store can acquire.
    tick_l1d(l1d, loop, decision)
    assert l1d.stats["lookahead_cancelled"] == 1
    assert not lower.requests and not l1d.mshrs
