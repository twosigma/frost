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

"""Service hypotheses preserve ownership and the observed DMA pause rule."""

import dataclasses
from pathlib import Path

from typing import Any

import pytest

from test_perf_model import _load, model
from test_perf_memory import advance
from test_perf_full_line import hierarchy, drain

service = _load("memory_service.py", "memory_service_unit_test")


def parameters(**changes: float) -> dict[str, float]:
    """Use distinguishable durations so every wait has a visible consequence."""
    values = dict(
        read_fixed=20.0,
        write_fixed=10.0,
        row_activate=3.0,
        row_precharge=4.0,
        refresh_interval=100.0,
        refresh_busy=20.0,
        read_to_write=5.0,
        write_to_read_same_group=6.0,
        write_to_read_other_group=2.0,
        burst=1.0,
    )
    values.update(changes)
    return values


def controller(**changes: float) -> tuple[Any, Any]:
    """Construct the optional endpoint without altering the default profile."""
    loop = model.EventLoop()
    config = model.DdrConfig(controller="ddr4", service=parameters(**changes))
    return loop, service.Ddr4Service(loop, config)


def submit(
    loop: Any, endpoint: Any, address: int, write: bool = False
) -> list[tuple[int, bool]]:
    """Submit one identity and collect its precise response edge."""
    result = []
    tx = model.AxiTransaction(
        address,
        write,
        model.TransactionId("test", "fill", 0, 5),
        lambda ok: result.append((loop.cycle, ok)),
        "test",
        axi_id=0,
    )
    assert endpoint.submit(tx)
    return result


def test_service_does_not_double_charge_fixed_read_write_means() -> None:
    """Fixed service is distinct from a cold row, transfer and refresh hold."""
    loop, endpoint = controller()
    read = submit(loop, endpoint, 0)
    advance(loop, 24)
    assert read == [(24, True)]
    loop.cycle = 30
    write = submit(loop, endpoint, 512, True)
    advance(loop, 41)
    assert write == [(41, True)]
    assert endpoint.stats["row_hits"] == 1
    assert endpoint.stats["direction_changes"] == 1


def test_conflicting_row_waits_for_precharge_and_activate() -> None:
    """A changed row costs seven cycles beyond the transfer and fixed response."""
    loop, endpoint = controller()
    submit(loop, endpoint, 0)
    advance(loop, 30)
    loop.cycle = 40
    result = submit(loop, endpoint, 1 << 16)
    advance(loop, 68)
    assert result == [(68, True)]
    assert endpoint.stats["row_conflicts"] == 1


def test_refresh_tail_uses_configuration_period_without_random_jitter() -> None:
    """A request in the blackout waits; a later request does not repeat it."""
    loop, endpoint = controller()
    loop.cycle = 105
    blocked = submit(loop, endpoint, 0)
    advance(loop, 144)
    assert blocked == [(144, True)]
    loop.cycle = 150
    clear = submit(loop, endpoint, 512)
    advance(loop, 171)
    assert clear == [(171, True)]
    assert endpoint.stats["refresh_events"] == 1


def test_rejected_identity_does_not_advance_row_or_bus_state() -> None:
    """Backpressure must not reserve phantom memory commands."""
    loop, endpoint = controller()
    submit(loop, endpoint, 0)
    state = (list(endpoint.rows), endpoint.bus_ready, dict(endpoint.stats))
    tx = model.AxiTransaction(
        1 << 16,
        False,
        model.TransactionId("test", "fill", 0, 5),
        lambda ok: None,
        "test",
        axi_id=0,
    )
    assert not endpoint.submit(tx)
    assert endpoint.rows == state[0] and endpoint.bus_ready == state[1]
    assert endpoint.stats["read_service_samples"] == state[2]["read_service_samples"]


def test_periodic_dma_has_one_identity_and_seven_quiet_edges() -> None:
    """The final response drains before pause expires and a new burst starts."""
    memory, loop = hierarchy(l2_coherent_home=True, l1d_recall_controller=True)
    dma = service.CoherentDma(
        memory,
        dict(
            kind="copy", src=0x88000000, dst=0x89000000, bytes=64, period=1000, start=10
        ),
    )
    assert not dma.paused()
    for _ in range(900):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        assert dma.stats["accepted"] - dma.stats["completed"] in (0, 1)
        if dma.stats["completed"] == 4:
            break
        loop.cycle += 1
    assert dma.stats["completed"] == 4 and not dma.active
    assert dma.paused()
    # Check exact quiet_until boundary: paused at quiet_until - 1, unpaused at quiet_until.
    advance(loop, dma.quiet_until - 2)
    assert loop.cycle == dma.quiet_until - 1
    assert dma.paused()
    advance(loop, dma.quiet_until - 1)
    assert loop.cycle == dma.quiet_until
    assert not dma.paused()
    dma.stop()
    drain(memory, loop)
    assert dma.stats["accepted"] == dma.stats["completed"]
    assert memory.l2.stats["dma_probes"] == 4
    assert memory.l1d.stats["recall_probes"] == 4
    assert not memory.l2._home_live


def test_dma_pause_keeps_training_and_drains_existing_prefetch_offer() -> None:
    """Pause gates new loading, not observation or an already registered D."""
    cfg = dataclasses.replace(
        model.ModelConfig(),
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_bytes=4096,
        l1d_bytes=1024,
    )
    loop = model.EventLoop()
    memory = model.CpuTopMemoryHierarchy(cfg, loop)
    pf = memory.prefetcher
    pf.streams[0] = model.PrefetchStream(0x80000000 // 64, True)
    pf.live[0] = 0x80000100 // 64
    pf.offers.append((0, 0, 0x80000100 // 64))
    pf.observations.append((0, 0x80000040 // 64))
    pf.dma_pause = lambda: True
    pf._pump()
    advance(loop, 30)
    assert pf.stats["observations"] == 1
    assert pf.stats["issued"] == 1
    assert pf.streams[0].line == 0x80000040 // 64
    assert pf.stats["dma_pause_stall"] > 0


def test_service_and_full_line_default_are_not_promoted() -> None:
    """Candidate accuracy gates cannot be bypassed by a new constructor default."""
    config = model.ModelConfig()
    assert not config.l1d_lookahead_hints
    assert not config.l1d_recall_controller
    assert not config.l2_coherent_home
    assert config.l2_lookup_interval_cycles == 1
    assert config.l2_prefetch_room_delay_cycles == 0
    assert not config.l1d_full_line_stores
    assert config.ddr.controller == "behavioral"
    assert config.ddr.service is None
    assert config.ddr.write_latency_cycles is None
    record = model.configuration_record(config)
    for opt_in in (
        "l1d_full_line_stores",
        "l1d_recall_controller",
        "l2_coherent_home",
    ):
        assert opt_in not in record
    assert "service" not in record["ddr"]
    assert "write_latency_cycles" not in record["ddr"]
    memory = model.CpuTopMemoryHierarchy(config, model.EventLoop())
    assert type(memory.l2) is model.CacheLevel


def test_experiment_profiles_select_independent_mechanisms() -> None:
    """Loading either public option leaves the other mechanism disabled."""
    directory = Path(__file__).resolve().parents[1] / "perf-modeling/configs"
    stores = model.load_config(directory / "l1d_full_line_experiment.json")
    ddr = model.load_config(directory / "ddr4_service_experiment.json")
    assert stores.l1d_full_line_stores and stores.ddr.controller == "behavioral"
    assert ddr.ddr.controller == "ddr4" and not ddr.l1d_full_line_stores
    loop = model.EventLoop()
    endpoint = model.SocTopModel(ddr, loop).ddr
    assert endpoint.parameters.read_fixed == ddr.ddr.service["read_fixed"]
    # The row and refresh settings must survive JSON loading without changing
    # the behavioral endpoint or enabling the disjoint-buffer DMA adapter.
    assert endpoint.parameters.refresh_interval > endpoint.parameters.refresh_busy
    response = submit(loop, endpoint, 0)
    advance(loop, 100)
    assert len(response) == 1 and response[0][1]
    assert endpoint.stats["read_service_samples"] == 1
    assert model.ModelConfig().ddr.controller == "behavioral"
    assert not model.ModelConfig().l1d_full_line_stores


@pytest.mark.parametrize(
    "bad",
    [
        dict(refresh_interval=0),
        dict(read_fixed=-1),
        dict(burst=0),
        dict(refresh_busy=float("nan")),
    ],
)
def test_invalid_service_parameters_are_rejected(bad: dict[str, float]) -> None:
    """No invalid fitted value may enter the event scheduler."""
    with pytest.raises(ValueError):
        service.ServiceParameters(**parameters(**bad))


def test_write_to_read_turnaround_distinguishes_bank_groups() -> None:
    """Same-group W->R waits longer than cross-group W->R on open rows."""
    # Pre-open rows in banks 0 (bg 0), 1 (bg 1), and 2 (bg 0), then measure
    # back-to-back write->read turnaround from bank 0 to bank 2 vs bank 1.
    for other_bank, expected_turn in [(2, 6.0), (1, 2.0)]:
        loop, endpoint = controller(row_activate=0.0, row_precharge=0.0)
        wr = submit(loop, endpoint, 0, write=True)
        advance(loop, 15)
        assert wr == [(11, True)]
        # Issue read at cycle 1 right after bus_ready=1.0 on a fresh controller
        loop2, ep2 = controller(row_activate=0.0, row_precharge=0.0)
        assert submit(loop2, ep2, 0, write=True) == []
        # Next cycle (cycle 0, same cycle as write) submit read to other_bank
        # with distinct axi_id so both are accepted immediately.
        read_done: list[tuple[int, bool]] = []
        tx = model.AxiTransaction(
            other_bank * 64,
            False,
            model.TransactionId("test", "fill", 1, 5),
            lambda ok, out=read_done, lp=loop2: out.append((lp.cycle, ok)),
            "test",
            axi_id=1,
        )
        assert ep2.submit(tx)
        advance(loop2, 40)
        # Write bus_ready = 0 + burst(1) = 1; read starts at 1 + expected_turn,
        # finishes bus at 1 + expected_turn + burst(1), plus read_fixed(20).
        expected_cycle = int(1 + expected_turn + 1 + 20)
        assert read_done == [(expected_cycle, True)]
        assert ep2.stats["direction_changes"] == 1


def test_mid_burst_refresh_wrap_closes_rows_and_activates_after_blackout() -> None:
    """A transfer straddling refresh_at moves past blackout and re-opens its row."""
    loop, endpoint = controller()
    # Open row 0 in bank 0 and bank 1 well before refresh_at=100.
    submit(loop, endpoint, 0)
    advance(loop, 30)
    loop.cycle = 35
    submit(loop, endpoint, 64)
    advance(loop, 65)
    assert endpoint.rows[0] == 0 and endpoint.rows[1] == 0
    # Submit row-hit to bank 0 at cycle 99: start=99, start+burst=100 >= 100.
    # Wrap sets start = 100 + 20 + 3 = 123, bus_ready = 124, latency = 20 + 124 - 99 = 45.
    loop.cycle = 99
    wrapped = submit(loop, endpoint, 512)
    advance(loop, 150)
    assert wrapped == [(144, True)]
    assert endpoint.stats["refresh_events"] == 1
    # Bank 1 was closed by the refresh, so its next access pays row_activate.
    assert endpoint.rows[1] is None
    closed_before = endpoint.stats["closed_rows"]
    loop.cycle = 160
    reopen = submit(loop, endpoint, 64)
    advance(loop, 190)
    assert reopen == [(184, True)]
    assert endpoint.stats["closed_rows"] == closed_before + 1


def test_multibank_concurrent_open_rows_preserve_row_hits() -> None:
    """Distinct rows in separate banks stay open simultaneously without conflicts."""
    loop, endpoint = controller()
    # Bank 0 row 0, then bank 1 row 1, then hit both again.
    addr_b0_r0 = (0 << 16) | (0 << 6)
    addr_b1_r1 = (1 << 16) | (1 << 6)
    submit(loop, endpoint, addr_b0_r0)
    advance(loop, 30)
    loop.cycle = 35
    submit(loop, endpoint, addr_b1_r1)
    advance(loop, 65)
    assert endpoint.stats["row_conflicts"] == 0
    assert endpoint.stats["closed_rows"] == 2
    loop.cycle = 70
    hit0 = submit(loop, endpoint, addr_b0_r0 | 512)
    advance(loop, 95)
    assert hit0 == [(91, True)]
    loop.cycle = 130  # after refresh at 100..120; check before refresh instead
    # Verify both hits before the first refresh at cycle 100 on a wider refresh interval.
    loop2, ep2 = controller(refresh_interval=1000.0)
    submit(loop2, ep2, addr_b0_r0)
    advance(loop2, 30)
    loop2.cycle = 35
    submit(loop2, ep2, addr_b1_r1)
    advance(loop2, 65)
    loop2.cycle = 70
    h0 = submit(loop2, ep2, addr_b0_r0 | 512)
    advance(loop2, 95)
    loop2.cycle = 100
    h1 = submit(loop2, ep2, addr_b1_r1 | 512)
    advance(loop2, 125)
    assert h0 == [(91, True)] and h1 == [(121, True)]
    assert ep2.stats["row_hits"] == 2
    assert ep2.stats["row_conflicts"] == 0


def test_ddr4_address_decode_matches_x3_ecc_reader() -> None:
    """Bank, bank-group, column and row bit positions match x3_ecc_reader.sv."""
    reader = (
        Path(__file__).resolve().parents[1] / "boards/x3/x3_ecc_reader.sv"
    ).read_text(encoding="utf-8")
    assert "{ffa[40:24], ffa[17:11], ffa[1:0], ffa[2], 6'b0}" in reader

    def x3_offset(row: int, col_hi: int, bank_in_group: int, bg: int) -> int:
        return (row << 16) | (col_hi << 9) | (bank_in_group << 7) | (bg << 6)

    loop, endpoint = controller(refresh_interval=1000.0)
    base = x3_offset(row=3, col_hi=0, bank_in_group=1, bg=0)
    submit(loop, endpoint, base)
    advance(loop, 30)
    # Changing column[9:3] (bits 15:9) stays in the same bank and row -> row hit.
    loop.cycle = 35
    submit(loop, endpoint, x3_offset(row=3, col_hi=5, bank_in_group=1, bg=0))
    advance(loop, 65)
    assert endpoint.stats["row_hits"] == 1
    assert endpoint.stats["row_conflicts"] == 0
    # Changing row (bit 16+) in the same bank -> row conflict.
    loop.cycle = 70
    submit(loop, endpoint, x3_offset(row=4, col_hi=0, bank_in_group=1, bg=0))
    advance(loop, 110)
    assert endpoint.stats["row_conflicts"] == 1
    # Changing bank_in_group (bits 8:7) opens a distinct bank in the SAME group.
    loop.cycle = 120
    submit(
        loop, endpoint, x3_offset(row=9, col_hi=0, bank_in_group=2, bg=0), write=True
    )
    # Immediately read bank_in_group=1, bg=0 (same group -> turn=6) vs bg=1 (other -> turn=2).
    same_bg: list[tuple[int, bool]] = []
    assert endpoint.submit(
        model.AxiTransaction(
            x3_offset(row=4, col_hi=1, bank_in_group=1, bg=0),
            False,
            model.TransactionId("test", "fill", 1, 5),
            lambda ok: same_bg.append((loop.cycle, ok)),
            "test",
            axi_id=1,
        )
    )
    advance(loop, 160)
    # Write activated closed bank (120 + 3 + 1 = 124 bus_ready);
    # read hit row 4 in bank (1,0), same bg: max(124+6, 120)=130, bus_ready=131, +20=151.
    assert same_bg == [(151, True)]


def test_coherent_dma_fill_kind_and_missed_periods() -> None:
    """Fill DMA issues write-only sectors and counts overrun periods cleanly."""
    memory, loop = hierarchy(l2_coherent_home=True, l1d_recall_controller=True)
    dma = service.CoherentDma(
        memory,
        dict(kind="fill", dst=0x89000000, bytes=64, period=20, start=10),
    )
    for _ in range(1200):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        if dma.stats["completed"] == 2:
            break
        loop.cycle += 1
    # 64B fill = 2 write sectors (unlike 64B copy = 4 read+write sectors).
    assert dma.stats["completed"] == 2 and not dma.active
    assert dma.stats["bursts"] == 1
    # Trigger a second start while active to verify missed_periods accounting.
    dma2 = service.CoherentDma(
        memory,
        dict(kind="fill", dst=0x8A000000, bytes=64, period=1000, start=5),
    )
    # Schedule an overlapping start while the burst is active.
    loop.at(loop.cycle + 8, dma2._start)
    for _ in range(1000):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        if dma2.stats["completed"] == 2:
            break
        loop.cycle += 1
    assert dma2.stats["missed_periods"] == 1
    dma.stop()
    dma2.stop()
    drain(memory, loop)


def test_real_coherent_dma_pauses_and_resumes_prefetch_across_quiet_edge() -> None:
    """Real CoherentDma stalls new prefetch offers until quiet_until, then resumes."""
    memory, loop = hierarchy(
        l2_prefetch=True,
        l2_coherent_home=True,
        l1d_recall_controller=True,
        l2_bytes=4096,
        l1d_bytes=1024,
    )
    dma = service.CoherentDma(
        memory,
        dict(kind="fill", dst=0x89000000, bytes=32, period=5000, start=4),
    )
    pf = memory.prefetcher
    # Train a confirmed prefetch stream while the DMA burst is active.
    pf.observe(0x80000000 // 64)
    pf.observe(0x80000040 // 64)
    stalled_during_pause = False
    while loop.cycle < 1000:
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        if dma.paused() and pf.stats["dma_pause_stall"] > 0:
            stalled_during_pause = True
        if dma.stats["completed"] == 1 and loop.cycle == dma.quiet_until - 1:
            assert dma.paused()
            issued_before_resume = pf.stats["issued"]
            break
        loop.cycle += 1
    assert stalled_during_pause
    # Advance past quiet_until and verify prefetches resume without stopping DMA manually.
    for _ in range(80):
        loop.run_ready()
        memory.l1d.step()
        memory.l1d.service_replays()
        memory.l1d.step_after_loads()
        loop.cycle += 1
    assert not dma.paused()
    assert pf.stats["issued"] > issued_before_resume
    dma.stop()
    drain(memory, loop)


def test_tool_configuration_records_preserve_origin_main_schema() -> None:
    """Core summaries omit null write latency; tools retain their existing null key."""
    default = model.ModelConfig()
    core_record = model.configuration_record(default)
    assert "write_latency_cycles" not in core_record["ddr"]

    tool_record = model.configuration_record(default, include_null_write_latency=True)
    assert "write_latency_cycles" in tool_record["ddr"]
    assert tool_record["ddr"]["write_latency_cycles"] is None
    assert "service" not in tool_record["ddr"]
    for opt_in in (
        "l1d_full_line_stores",
        "l1d_recall_controller",
        "l2_coherent_home",
    ):
        assert opt_in not in tool_record

    calibration = _load("tools/board_calibration.py", "board_cal_schema_test")
    sweep = _load("tools/sweep_memory.py", "sweep_schema_test")
    vcu_dir = (
        Path(__file__).resolve().parents[1] / "perf-modeling/results/vcu118_sync10i"
    )
    manifest, _, platform_cfg = calibration.load_set(vcu_dir)
    cal_header = calibration.compare(manifest, {"points": []}, platform_cfg)
    assert "write_latency_cycles" in cal_header["configuration"]["ddr"]
    assert cal_header["configuration"]["ddr"]["write_latency_cycles"] is None
    assert "service" not in cal_header["configuration"]["ddr"]
    assert "l2_coherent_home" not in cal_header["configuration"]

    probe = sweep.controller_probe(1, 80, 1, 8, 256)
    assert "write_latency_cycles" in probe["configuration"]["ddr"]
    assert probe["configuration"]["ddr"]["write_latency_cycles"] is None
    assert "service" not in probe["configuration"]["ddr"]
    assert "l2_coherent_home" not in probe["configuration"]
