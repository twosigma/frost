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

"""Unit tests for fetch_provider, the instruction fetch provider for cached DDR.

The bench stands in for the core, which drives i_pc as fetch_pc_decoupled would and
consumes valid windows, and for the L1I line port, which accepts fill requests
and returns patterned lines. The RTL's simulation-only reference check of the
folded valid bit (window_ready_q) runs throughout.
"""

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

CLOCK_PERIOD_NS = 10
LINE_BYTES = 32
DDR_BASE = 0x8000_0000
TIMEOUT = 2_000


def _load_generator() -> ModuleType:
    """Import the offline predecode generator as the sideband golden model."""
    path = (
        Path(__file__).resolve().parents[3]
        / "sw"
        / "common"
        / "generate_imem_predecode_init.py"
    )
    spec = importlib.util.spec_from_file_location("generate_imem_predecode_init", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GENERATOR = _load_generator()


def _word_at(addr: int) -> int:
    """Return a deterministic 32-bit pattern for any word address."""
    return (addr * 0x01000193 + 0x5BD1E995) & 0xFFFF_FFFF


def _line_at(line_addr: int, line_bytes: int = LINE_BYTES) -> int:
    """Build a patterned line of the requested byte width."""
    value = 0
    for w in range(line_bytes // 4):
        value |= _word_at(line_addr + 4 * w) << (32 * w)
    return value


def _drive_pc(dut: Any, pc: int) -> None:
    """Drive the fetch ask: the VA and, translation off, its identical PA pair."""
    dut.i_pc.value = pc
    dut.i_pa0.value = pc & 0xFFFF_FFFF
    dut.i_pa1.value = (pc + 4) & 0xFFFF_FFFF


def _clear_inputs(dut: Any) -> None:
    _drive_pc(dut, 0)
    # Physical side of the ask: resolved, clean, contiguous.
    dut.i_pa_valid.value = 1
    dut.i_fault0.value = 0
    dut.i_fault0_page.value = 0
    dut.i_fault1.value = 0
    dut.i_fault1_page.value = 0
    dut.i_line_after_ok.value = 1
    dut.i_retarget.value = 0
    dut.i_fetch_replay_consume.value = 0
    dut.i_need_word1.value = 0
    dut.i_pipeline_stall.value = 0
    dut.i_l1i_miss_outstanding.value = 0
    dut.i_line_req_ready.value = 0
    dut.i_line_resp_valid.value = 0
    dut.i_line_resp_error.value = 0
    dut.i_line_resp_id.value = 0
    dut.i_line_resp_rdata.value = 0
    dut.i_invalidate.value = 0


async def _setup(dut: Any) -> None:
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    dut.i_rst.value = 1
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)


async def _line_slave(
    dut: Any,
    latency: int,
    log: list[int],
    *,
    latencies: Sequence[int] = (),
    accept_gap: int = 0,
    inflight: list[tuple[int, int]] | None = None,
    responses: list[tuple[int, int]] | None = None,
    errors: set[int] | None = None,
) -> None:
    """Serve patterned lines on the line port with several requests in flight.

    Every request is accepted (after ``accept_gap`` idle cycles) and answered
    ``latency`` cycles later, tagged with its id. Request n uses
    ``latencies[n]`` instead while the sequence lasts, so a later request can
    be answered before an earlier one. One response goes out per cycle, the
    earliest due first. ``inflight`` (if given) mirrors the slave's pending
    (id, addr) list, and ``responses`` records the (id, addr) of each response
    in the order sent.
    """
    pending: list[tuple[int, int, int, int]] = []  # (due_cycle, seq, id, addr)
    cycle = 0
    gap = 0
    accepted = 0
    while True:
        await FallingEdge(dut.i_clk)
        cycle += 1
        # Response side first (the provider sees it this cycle).
        dut.i_line_resp_valid.value = 0
        due = [e for e in pending if e[0] <= cycle]
        if due:
            entry = min(due)
            pending.remove(entry)
            dut.i_line_resp_valid.value = 1
            dut.i_line_resp_id.value = entry[2]
            dut.i_line_resp_rdata.value = _line_at(
                entry[3], len(dut.i_line_resp_rdata) // 8
            )
            dut.i_line_resp_error.value = int(errors is not None and entry[3] in errors)
            if responses is not None:
                responses.append((entry[2], entry[3]))
        # Request side: accept one per cycle unless in an accept gap.
        dut.i_line_req_ready.value = 0
        if gap > 0:
            gap -= 1
        elif int(dut.o_line_req_valid.value) == 1:
            addr = int(dut.o_line_req_addr.value)
            rid = int(dut.o_line_req_id.value)
            log.append(addr)
            wait = latencies[accepted] if accepted < len(latencies) else latency
            pending.append((cycle + wait, accepted, rid, addr))
            accepted += 1
            dut.i_line_req_ready.value = 1
            gap = accept_gap
        if inflight is not None:
            inflight[:] = [(e[2], e[3]) for e in pending]


async def _wait_valid(dut: Any) -> None:
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        if int(dut.o_instr_valid.value) == 1:
            return
    raise AssertionError("o_instr_valid never asserted")


async def _wait_window(dut: Any, addr: int) -> None:
    """Wait until the valid window for addr is presented, then verify it.

    Used for initial alignment after a PC jump. Under the fetch contract,
    valid windows for an earlier ask may pass first; the core squashes those
    with its holdoff, and the bench skips them.
    """
    base = addr & ~0x3
    want0 = _word_at(base)
    want1 = _word_at(base + 4)
    want = (want1 << 32) | want0
    mask = _window_mask(base)
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        if int(dut.o_instr_valid.value) == 1 and (int(dut.o_instr.value) & mask) == (
            want & mask
        ):
            _check_window(dut, addr)
            return
    raise AssertionError(f"window for 0x{addr:08x} never presented")


def _is_short(base: int) -> bool:
    """Return whether the window is short: the last word of a 32-byte line."""
    return (base & 0x1C) == 0x1C


def _window_mask(base: int) -> int:
    return 0xFFFF_FFFF if _is_short(base) else (1 << 64) - 1


def _check_window(dut: Any, addr: int) -> None:
    """Assert the presented window is the two words at addr (word-aligned).

    A short window (the last word of a line) carries word 0 only: it may
    publish before word 1's line lands, so word 1 and its sideband are
    unchecked (the front end never uses them).
    """
    base = addr & ~0x3
    short = _is_short(base)
    want0 = _word_at(base)
    want1 = _word_at(base + 4)
    got = int(dut.o_instr.value)
    if short:
        got = (got & 0xFFFF_FFFF) | (want1 << 32)
    assert got == ((want1 << 32) | want0), (
        f"window @0x{addr:08x}: got 0x{got:016x} want 0x{((want1 << 32) | want0):016x}"
    )
    sb = int(dut.o_instr_sideband.value)
    width = _GENERATOR.SIDEBAND_WIDTH
    want_sb = (_GENERATOR.make_sideband(want1) << width) | _GENERATOR.make_sideband(
        want0
    )
    if short:
        sb = (sb & ((1 << width) - 1)) | (want_sb & ~((1 << width) - 1))
    hex_digits = (2 * width + 3) // 4
    assert sb == want_sb, (
        f"sideband @0x{addr:08x}: got 0x{sb:0{hex_digits}x} "
        f"want 0x{want_sb:0{hex_digits}x}"
    )
    bank_sel = (base >> 2) & 1
    assert int(dut.o_instr_bank_sel_r.value) == bank_sel

    # The provider's IF timing replicas carry the same sideband subsets in
    # stable physical {odd,even} order.  Exercise both capture-edge orderings
    # as the walk alternates word parity.
    sb0 = _GENERATOR.make_sideband(want0)
    sb1 = _GENERATOR.make_sideband(want1)
    metadata0 = _GENERATOR.make_pc_metadata_replica(want0, sb0)
    metadata1 = _GENERATOR.make_pc_metadata_replica(want1, sb1)
    pairability0 = (((sb0 >> _GENERATOR.SB_PAIRABLE_NATIVE_LO) & 1) << 1) | (
        (sb0 >> _GENERATOR.SB_EVEN_LOCAL_PAIR_VALID) & 1
    )
    pairability1 = (((sb1 >> _GENERATOR.SB_PAIRABLE_NATIVE_LO) & 1) << 1) | (
        (sb1 >> _GENERATOR.SB_EVEN_LOCAL_PAIR_VALID) & 1
    )
    slot2_start0 = (sb0 >> _GENERATOR.SB_SLOT2_START_VALID_LO) & 1
    slot2_start1 = (sb1 >> _GENERATOR.SB_SLOT2_START_VALID_LO) & 1
    if bank_sel:
        want_metadata = (metadata0 << 4) | metadata1
        want_pairability = (pairability0 << 2) | pairability1
        want_slot2_start = (slot2_start0 << 1) | slot2_start1
    else:
        want_metadata = (metadata1 << 4) | metadata0
        want_pairability = (pairability1 << 2) | pairability0
        want_slot2_start = (slot2_start1 << 1) | slot2_start0
    got_metadata = int(dut.o_pc_metadata_by_parity.value)
    got_pairability = int(dut.o_pc_pairability_by_parity.value)
    got_slot2_start = int(dut.o_slot2_start_valid_lo_by_parity.value)
    if short:
        # A short window's word 0 is odd: only the odd (upper) halves are defined.
        got_metadata = (got_metadata & 0xF0) | (want_metadata & 0x0F)
        got_pairability = (got_pairability & 0xC) | (want_pairability & 0x3)
        got_slot2_start = (got_slot2_start & 0x2) | (want_slot2_start & 0x1)
    assert got_metadata == want_metadata
    assert got_pairability == want_pairability
    assert got_slot2_start == want_slot2_start

    served_word = (addr >> 2) & 0x3FFF_FFFF
    assert int(dut.o_served_word.value) == served_word
    assert int(dut.o_served_last_word.value) == ((served_word + 1) & 0x3FFF_FFFF)
    assert int(dut.o_served_prev_word.value) == ((served_word - 1) & 0x3FFF_FFFF)
    assert int(dut.o_served_prev_word_valid.value) == int(served_word != 0)


@cocotb.test()
async def test_low_addresses_stay_idle(dut: Any) -> None:
    """Low BRAM fetches are handled outside this provider."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=2, log=reqs))

    for pc in (0x100, 0x104, 0x108, 0x10C, 0x200):
        _drive_pc(dut, pc)
        await FallingEdge(dut.i_clk)
        assert int(dut.o_instr_valid.value) == 0
        assert int(dut.o_line_req_valid.value) == 0

    assert reqs == []


@cocotb.test()
async def test_ddr_fill_walk_and_straddle(dut: Any) -> None:
    """DDR fill, sequential walk, line straddle, and next-line prefetch."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=6, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)
    # The window's second word, DDR_BASE+4, is in the same line, so the first
    # request is that line; the next-line prefetch follows it.
    assert reqs[0] == DDR_BASE

    # Walk the whole first line; the boundary window (offset 0x1C) needs the
    # prefetched second line and must stay valid once it arrives.
    pc = DDR_BASE
    for _ in range(7):
        pc += 4
        _drive_pc(dut, pc)
        await _wait_valid(dut)
        _check_window(dut, pc)
    assert DDR_BASE + 32 in reqs  # next-line prefetch happened

    # Continue into the second line and the third (prefetch keeps ahead).
    for _ in range(8):
        pc += 4
        _drive_pc(dut, pc)
        await _wait_valid(dut)
        _check_window(dut, pc)
    assert DDR_BASE + 64 in reqs


@cocotb.test()
async def test_ready_windows_publish_back_to_back(dut: Any) -> None:
    """Folding the next-ask match into readiness adds no delivery bubble."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=2, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)

    # All of these windows live in the already-resident first line.  A valid
    # cycle selects the live PC as fetch_addr and ask_d on the same edge, so the
    # next window must publish immediately on the following cycle.
    for offset in (4, 8, 12, 16):
        _drive_pc(dut, DDR_BASE + offset)
        await FallingEdge(dut.i_clk)
        assert int(dut.o_instr_valid.value) == 1, f"delivery bubble at +0x{offset:x}"
        _check_window(dut, DDR_BASE + offset)


@cocotb.test()
async def test_redirect_while_unserved_retargets(dut: Any) -> None:
    """A redirect during a miss abandons the old ask for the new target."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=20, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)  # miss; fill takes 20+ cycles
    for _ in range(5):
        await FallingEdge(dut.i_clk)
    for _ in range(3):
        await FallingEdge(dut.i_clk)
        assert int(dut.o_instr_valid.value) == 0

    # Redirect while unserved: the core moves the PC once (then holds).
    target = DDR_BASE + 0x1000
    _drive_pc(dut, target)
    await _wait_window(dut, target)
    assert DDR_BASE in reqs and target in reqs


@cocotb.test()
async def test_explicit_redirect_after_accepted_window_retargets(dut: Any) -> None:
    """i_retarget replaces the owed ask on the cycle right after an accepted window."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=3, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)

    # The accepted window points fetch at a cold, translated address. This
    # becomes the normal next owed ask and sets accepted_prev_q, but the
    # missing line prevents immediate publication.
    old_ask = DDR_BASE + 0x1000
    _drive_pc(dut, old_ask)
    dut.i_pa_valid.value = 1
    await FallingEdge(dut.i_clk)
    assert int(dut.accepted_prev_q.value) == 1
    assert int(dut.ask_q.value) == old_ask
    assert int(dut.ask_pa_valid_q.value) == 1
    assert int(dut.o_instr_valid.value) == 0

    # A recovery lands on the cycle right after that accepted window. PC
    # movement alone counts as flow here, so i_retarget must override it and
    # replace the resolved ask at the next edge.
    target = DDR_BASE + 0x2000
    _drive_pc(dut, target)
    dut.i_pa_valid.value = 1
    await Timer(1, unit="ns")
    assert int(dut.retarget_now.value) == 0
    assert int(dut.ask_d.value) == old_ask
    dut.i_retarget.value = 1
    await Timer(1, unit="ns")
    assert int(dut.retarget_now.value) == 1
    assert int(dut.ask_d.value) == target
    await FallingEdge(dut.i_clk)
    assert int(dut.ask_q.value) == target
    dut.i_retarget.value = 0

    await _wait_window(dut, target)
    assert target in reqs


@cocotb.test()
async def test_accepted_leading_prediction_keeps_branch_ask_until_served(
    dut: Any,
) -> None:
    """A PC move right after an accepted window, without i_retarget, keeps the ask.

    The branch's window stays owed until it is served; only then does the ask
    advance to the live PC.
    """
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=12, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)

    # The accepted resident window advances the owed ask to a cold branch PC.
    branch_pc = DDR_BASE + 0x1000
    target = DDR_BASE + 0x2000
    _drive_pc(dut, branch_pc)
    await FallingEdge(dut.i_clk)
    assert int(dut.accepted_prev_q.value) == 1
    assert int(dut.ask_q.value) == branch_pc
    assert not dut.o_instr_valid.value

    # Model a leading slot-1 prediction: fetch moves to the target at once, and
    # IF raises no i_retarget. The move follows an accepted window, so
    # accepted_prev_q masks it and the branch's window stays owed.
    _drive_pc(dut, target)
    await Timer(1, unit="ns")
    assert not dut.i_retarget.value
    assert not dut.retarget_now.value

    branch_served = False
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        if dut.o_instr_valid.value:
            _check_window(dut, branch_pc)
            branch_served = True
            break
        assert int(dut.ask_q.value) == branch_pc
    assert branch_served, "the retained branch ask never produced its window"

    # Only after that owed response is presented may the ask advance to the
    # target that has remained on the live PC input.
    await FallingEdge(dut.i_clk)
    assert int(dut.ask_q.value) == target
    assert branch_pc in reqs


@cocotb.test()
@cocotb.parametrize(stalled=[False, True])
async def test_invalidate_discards_inflight_fill(dut: Any, stalled: bool) -> None:
    """A clear discards an in-flight fill, including while fetch is stalled."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=12, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    # Let the fill launch, then invalidate mid-flight.
    for _ in range(4):
        await FallingEdge(dut.i_clk)
    assert len(reqs) >= 1
    dut.i_pipeline_stall.value = int(stalled)
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0
    if stalled:
        for _ in range(16):
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_instr_valid.value)
        dut.i_pipeline_stall.value = 0

    # The discarded fill completes; valid may only come from a fresh fill of
    # the line, so a second request for DDR_BASE must be observed by the time
    # the window turns valid.
    await _wait_valid(dut)
    _check_window(dut, DDR_BASE)
    assert reqs.count(DDR_BASE) >= 2, f"expected a refill of the line, reqs={reqs}"


@cocotb.test()
async def test_cold_redirect_keeps_two_fills_in_flight(dut: Any) -> None:
    """A cold window's line and the following line fill concurrently."""
    await _setup(dut)
    reqs: list[int] = []
    inflight: list[tuple[int, int]] = []
    cocotb.start_soon(_line_slave(dut, latency=10, log=reqs, inflight=inflight))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    # Both requests go out well before the first response can land.
    for _ in range(6):
        await FallingEdge(dut.i_clk)
    assert reqs[:2] == [DDR_BASE, DDR_BASE + 32], f"requests: {[hex(r) for r in reqs]}"
    assert len(inflight) == 2, f"expected two fills in flight, slave holds {inflight}"
    ids = {rid for rid, _ in inflight}
    assert ids == {0, 1}, f"fill ids must be the slot numbers: {ids}"

    await _wait_window(dut, DDR_BASE)
    # The straddling boundary window needs the second line, which is already
    # resident: it publishes with no further request.
    n_reqs = len(reqs)
    _drive_pc(dut, DDR_BASE + 0x1C)
    await _wait_valid(dut)
    _check_window(dut, DDR_BASE + 0x1C)
    assert len(reqs) == n_reqs, "straddle window re-requested a resident line"


@cocotb.test()
async def test_out_of_order_fill_responses(dut: Any) -> None:
    """The following line's fill lands before the window's own line.

    The slave holds the first request's response back, so the provider has to
    route each response by its echoed id. No window may publish before the
    window's own line lands, and every window across the line boundary must
    be correct without another request for either line.
    """
    await _setup(dut)
    reqs: list[int] = []
    responses: list[tuple[int, int]] = []
    cocotb.start_soon(
        _line_slave(dut, latency=8, log=reqs, latencies=(16, 3), responses=responses)
    )

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _wait_valid(dut)
    # The window line is even (slot 0, id 0) and the following line odd.
    assert responses[:2] == [(1, DDR_BASE + 32), (0, DDR_BASE)], (
        f"responses before the first window: {[(i, hex(a)) for i, a in responses]}"
    )
    _check_window(dut, DDR_BASE)
    assert reqs[:2] == [DDR_BASE, DDR_BASE + 32]

    # Walk across the boundary and through the second line. Both lines must
    # already sit in their own slots.
    pc = DDR_BASE
    for _ in range(15):
        pc += 4
        _drive_pc(dut, pc)
        await _wait_valid(dut)
        _check_window(dut, pc)
    assert reqs.count(DDR_BASE) == 1 and reqs.count(DDR_BASE + 32) == 1, (
        f"a reordered line was requested again: {[hex(r) for r in reqs]}"
    )


@cocotb.test()
async def test_invalidate_discards_two_inflight_fills(dut: Any) -> None:
    """i_invalidate with both fills in flight: neither completing line validates."""
    await _setup(dut)
    reqs: list[int] = []
    inflight: list[tuple[int, int]] = []
    cocotb.start_soon(_line_slave(dut, latency=12, log=reqs, inflight=inflight))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    for _ in range(6):
        await FallingEdge(dut.i_clk)
    assert len(inflight) == 2
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0

    # Both lines are requested again by the time the window publishes.
    await _wait_valid(dut)
    _check_window(dut, DDR_BASE)
    assert reqs.count(DDR_BASE) >= 2 and reqs.count(DDR_BASE + 32) >= 2, f"reqs={reqs}"


@cocotb.test()
async def test_retarget_with_two_inflight_fills(dut: Any) -> None:
    """A redirect while both fills are in flight lands on the new target."""
    await _setup(dut)
    reqs: list[int] = []
    inflight: list[tuple[int, int]] = []
    cocotb.start_soon(_line_slave(dut, latency=16, log=reqs, inflight=inflight))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    for _ in range(6):
        await FallingEdge(dut.i_clk)
    assert len(inflight) == 2

    target = DDR_BASE + 0x2000
    _drive_pc(dut, target)
    await _wait_window(dut, target)
    assert target in reqs and target + 32 in reqs, f"reqs={reqs}"
    # The abandoned fills completed into their slots (no abort) and were
    # replaced; the walk from the target is correct.
    pc = target
    for _ in range(9):
        pc += 4
        _drive_pc(dut, pc)
        await _wait_valid(dut)
        _check_window(dut, pc)


async def _walk_lines(dut: Any, start: int, lines: int) -> None:
    """Walk word by word through ``lines`` lines from ``start``, checking each."""
    pc = start
    await _wait_window(dut, pc)
    for _ in range(lines * 8 - 1):
        pc += 4
        _drive_pc(dut, pc)
        await _wait_valid(dut)
        _check_window(dut, pc)


@cocotb.test()
async def test_victim_store_serves_reentered_lines(dut: Any) -> None:
    """A loop body that fits the slots plus the store re-enters with no L1I request.

    Six lines plus the next-line prefetch fit in the two slots and the
    six-entry store, so the second pass must be served entirely from them.
    """
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=6, log=reqs))

    await FallingEdge(dut.i_clk)
    # First pass over six lines: every line is fetched once (plus the
    # prefetch of the seventh).
    _drive_pc(dut, DDR_BASE)
    await _walk_lines(dut, DDR_BASE, 6)
    first_pass = len(reqs)
    assert reqs.count(DDR_BASE) == 1

    # Jump back to the start: the line is in the victim store, so the window
    # must come back without a single new line request, and the whole second
    # pass must be served from the slots and the store.
    _drive_pc(dut, DDR_BASE)
    await _walk_lines(dut, DDR_BASE, 6)
    assert len(reqs) == first_pass, (
        f"re-entry refetched lines: {[hex(r) for r in reqs[first_pass:]]}"
    )

    # The re-entry is quick: a third jump back publishes within a few cycles.
    _drive_pc(dut, DDR_BASE)
    for cycles in range(1, 8):
        await FallingEdge(dut.i_clk)
        if int(dut.o_instr_valid.value) == 1 and int(dut.o_served_word.value) == (
            DDR_BASE >> 2
        ):
            break
    else:
        raise AssertionError("re-entered window not published within 7 cycles")
    _check_window(dut, DDR_BASE)
    assert len(reqs) == first_pass


@cocotb.test()
async def test_victim_store_evicts_beyond_capacity(dut: Any) -> None:
    """A loop body larger than the slots plus the store refetches its oldest line."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=6, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _walk_lines(dut, DDR_BASE, 12)
    assert reqs.count(DDR_BASE) == 1
    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)
    assert reqs.count(DDR_BASE) == 2, f"the first line should have been evicted: {reqs}"


@cocotb.test()
async def test_victim_store_keeps_outer_loop_lines(dut: Any) -> None:
    """An inner loop's store traffic goes to free entries, not the outer loop's lines.

    A four-line outer loop encloses a two-line inner loop that runs three
    times per pass. Each inner re-entry copies lines back from the store,
    which frees their entries, and writes the lines the copies replace. The
    seven-line footprint (six lines plus the line after the inner loop) fits
    the two slots and the six-entry store, so after the first outer pass no
    line is fetched again.
    """
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=6, log=reqs))

    outer = DDR_BASE
    inner = DDR_BASE + 4 * LINE_BYTES
    await FallingEdge(dut.i_clk)
    first_pass = 0
    for outer_pass in range(4):
        _drive_pc(dut, outer)
        await _walk_lines(dut, outer, 4)
        for _ in range(3):
            _drive_pc(dut, inner)
            await _walk_lines(dut, inner, 2)
        if outer_pass == 0:
            first_pass = len(reqs)
    refetched = reqs[first_pass:]
    assert not refetched, (
        f"lines fetched again after the first pass: {[hex(r) for r in refetched]}"
    )


@cocotb.test()
async def test_line_wanted_on_its_way_to_the_store_is_not_fetched_again(
    dut: Any,
) -> None:
    """A slot's old line wanted back before it reaches the store is copied, not fetched.

    A loop runs from the middle of an even line A through the first window of
    the odd line B after it. Entering B, the next-line prefetch puts the line
    after B into A's slot, and one cycle later the loop is back in A while A
    is still in the slot's shadow on its way to the store. A must come back
    from the store: no line is fetched twice, and the store never holds a
    line twice (the RTL checks that on every store write).
    """
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=6, log=reqs))

    line_a = DDR_BASE + 8 * LINE_BYTES
    line_b = line_a + LINE_BYTES
    await FallingEdge(dut.i_clk)
    for _ in range(6):
        _drive_pc(dut, line_a + 16)
        await _wait_window(dut, line_a + 16)
        for pc in (line_a + 20, line_a + 24, line_a + 28, line_b):
            _drive_pc(dut, pc)
            await _wait_valid(dut)
            _check_window(dut, pc)
    assert sorted(reqs) == [line_a, line_b, line_b + LINE_BYTES], (
        f"line requests: {[hex(r) for r in reqs]}"
    )


@cocotb.test()
async def test_invalidate_drops_the_victim_store(dut: Any) -> None:
    """fence.i (i_invalidate) must not let a stored line be copied back."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=6, log=reqs))

    await FallingEdge(dut.i_clk)
    _drive_pc(dut, DDR_BASE)
    await _walk_lines(dut, DDR_BASE, 4)
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0
    before = reqs.count(DDR_BASE)
    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)
    assert reqs.count(DDR_BASE) == before + 1, (
        f"stale line served after invalidate: {reqs}"
    )


@cocotb.test()
async def test_perf_miss_stall_qualifies_frontend_progress(dut: Any) -> None:
    """Only a confirmed L1I miss that blocks publication counts as a stall."""
    await _setup(dut)

    _drive_pc(dut, DDR_BASE)
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    assert int(dut.o_instr_valid.value) == 0

    # The provider registers the cache's miss-outstanding level once more; with
    # no window available, it counts as a stall.
    dut.i_l1i_miss_outstanding.value = 1
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 1

    # A backend pipeline stall is the competing cause. The live i_pipeline_stall
    # term suppresses the count at once, and pipeline_stall_q suppresses it for
    # one more cycle after the stall drops.
    dut.i_pipeline_stall.value = 1
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 0
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 0

    dut.i_pipeline_stall.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 0
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 1

    # A redirect to low BRAM makes progress outside this provider even while
    # the old high-tier miss completes in the background.
    _drive_pc(dut, 0)
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 0

    _drive_pc(dut, DDR_BASE)
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 1

    dut.i_l1i_miss_outstanding.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.o_perf_miss_stall.value) == 0


@cocotb.test()
async def test_served_tags_preserve_full_virtual_pc(dut: Any) -> None:
    """Equal low 32 bits must not make distinct virtual fetches identical."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=4, log=reqs))

    low_pc = DDR_BASE + 0x180
    high_pc = low_pc + (1 << 32)
    _drive_pc(dut, low_pc)
    await _wait_window(dut, low_pc)
    assert int(dut.o_served_word.value) == low_pc >> 2

    # Translate the upper VA to the same physical line deliberately. The
    # payload may be a cache hit; its served identity must still be the VA.
    dut.i_retarget.value = 1
    _drive_pc(dut, high_pc)
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        if (
            int(dut.o_instr_valid.value)
            and int(dut.o_served_word.value) == high_pc >> 2
        ):
            break
    else:
        raise AssertionError("upper-VA served tag was truncated")
    assert int(dut.o_served_word.value) != low_pc >> 2


@cocotb.test()
async def test_invalidate_and_retarget_suppress_abandoned_fills(dut: Any) -> None:
    """Invalidate and retarget cycles must not launch fills for the abandoned ask."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=4, log=reqs))

    old_pc = DDR_BASE + 0x100
    new_pc = DDR_BASE + 0x200
    _drive_pc(dut, old_pc)
    await _wait_window(dut, old_pc)
    # Wait until the next-line prefetch (0x120) also completes so both slots are idle.
    for _ in range(20):
        await FallingEdge(dut.i_clk)
        if int(dut.fill_busy_q.value) == 0:
            break
    assert int(dut.fill_busy_q.value) == 0
    reqs.clear()

    # Invalidate while ask_pa0_q holds old_pc: must clear slots without starting a fill.
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    assert int(dut.fill_busy_q.value) == 0

    # On the next cycle, retarget to new_pc while ask_pa0_q still holds old_pc:
    # must suppress any fill for old_pc and load new_pc instead.
    dut.i_invalidate.value = 0
    dut.i_retarget.value = 1
    _drive_pc(dut, new_pc)
    await FallingEdge(dut.i_clk)
    assert int(dut.fill_busy_q.value) == 0

    dut.i_retarget.value = 0
    await _wait_window(dut, new_pc)
    assert old_pc not in reqs, f"abandoned line {old_pc:#x} was fetched: {reqs}"
    assert (old_pc + LINE_BYTES) not in reqs, (
        f"abandoned prefetch {old_pc + LINE_BYTES:#x} was fetched: {reqs}"
    )
    assert new_pc in reqs


@cocotb.test()
async def test_retarget_without_invalidate_suppresses_abandoned_fills(
    dut: Any,
) -> None:
    """Retargeting with no preceding i_invalidate suppresses abandoned fills."""
    await _setup(dut)
    reqs: list[int] = []
    # Return the window's own line quickly while keeping the next-line prefetch
    # fill outstanding across the accepted steering and retarget cycles.
    cocotb.start_soon(_line_slave(dut, latency=4, log=reqs, latencies=(2, 16)))

    _drive_pc(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)
    assert int(dut.fill_busy_q.value) == 0b10
    assert int(dut.o_instr_valid.value) == 1
    reqs.clear()

    # Accepted steering loads old_pc into ask_pa0_q while slot 0 is idle and
    # slot 1's prefetch fill is still outstanding, with i_invalidate=0.
    old_pc = DDR_BASE + 0x100
    new_pc = DDR_BASE + 0x200
    _drive_pc(dut, old_pc)
    await FallingEdge(dut.i_clk)
    assert int(dut.ask_pa_valid_q.value) == 1
    assert int(dut.ask_q.value) == old_pc
    assert int(dut.fill_busy_q.value) == 0b10
    assert int(dut.i_invalidate.value) == 0

    # Pulse i_retarget without any i_invalidate: slot 0 must not start a fill
    # for the abandoned old_pc while new_pc replaces it.
    dut.i_retarget.value = 1
    _drive_pc(dut, new_pc)
    await FallingEdge(dut.i_clk)
    assert int(dut.fill_busy_q.value) & 0b01 == 0
    assert int(dut.ask_q.value) == new_pc

    dut.i_retarget.value = 0
    await _wait_window(dut, new_pc)
    assert old_pc not in reqs, f"abandoned line {old_pc:#x} was fetched: {reqs}"
    assert (old_pc + LINE_BYTES) not in reqs, (
        f"abandoned prefetch {old_pc + LINE_BYTES:#x} was fetched: {reqs}"
    )
    assert new_pc in reqs


@cocotb.test()
async def test_retarget_without_invalidate_suppresses_victim_copy(dut: Any) -> None:
    """Retargeting with no preceding i_invalidate suppresses abandoned victim copies."""
    await _setup(dut)
    reqs: list[int] = []
    # Six fills precede the retarget test: 0x100/0x120, 0x180/0x1a0, 0x200/0x220.
    # Let 0x200 publish quickly while 0x220 stays outstanding in slot 1.
    cocotb.start_soon(
        _line_slave(dut, latency=4, log=reqs, latencies=(2, 2, 2, 2, 2, 16))
    )

    old_pc = DDR_BASE + 0x100
    mid_pc = DDR_BASE + 0x180
    base_pc = DDR_BASE + 0x200
    new_pc = DDR_BASE + 0x300

    # Warm old_pc into slot 0, then evict it into the victim store via mid_pc.
    for pc in (old_pc, mid_pc):
        _drive_pc(dut, pc)
        await _wait_window(dut, pc)
        for _ in range(20):
            await FallingEdge(dut.i_clk)
            if int(dut.fill_busy_q.value) == 0 and int(dut.ev_pending_q.value) == 0:
                break
        assert int(dut.fill_busy_q.value) == 0
        assert int(dut.ev_pending_q.value) == 0

    # Replace slot 0 with base_pc while slot 1's prefetch fill stays outstanding,
    # then wait for base_pc's own eviction into the victim store to drain.
    _drive_pc(dut, base_pc)
    await _wait_window(dut, base_pc)
    for _ in range(4):
        if int(dut.ev_pending_q.value) == 0:
            break
        await FallingEdge(dut.i_clk)
    assert int(dut.fill_busy_q.value) == 0b10
    assert int(dut.ev_pending_q.value) == 0
    assert int(dut.o_instr_valid.value) == 1
    reqs.clear()

    # Accepted steering loads old_pc (resident in the victim store) into ask_pa0_q.
    _drive_pc(dut, old_pc)
    await FallingEdge(dut.i_clk)
    assert int(dut.ask_pa_valid_q.value) == 1
    assert int(dut.ask_q.value) == old_pc
    assert int(dut.fill_busy_q.value) == 0b10
    assert int(dut.i_invalidate.value) == 0

    # Pulse i_retarget without i_invalidate: must suppress the victim-store copy
    # of old_pc into slot 0 while new_pc replaces it.
    dut.i_retarget.value = 1
    _drive_pc(dut, new_pc)
    await Timer(1, unit="ns")
    assert int(dut.copy_now.value) == 0
    await FallingEdge(dut.i_clk)
    assert int(dut.ev_pending_q.value) == 0
    assert int(dut.ask_q.value) == new_pc

    dut.i_retarget.value = 0
    await _wait_window(dut, new_pc)
    assert old_pc not in reqs, f"abandoned line {old_pc:#x} was fetched: {reqs}"
    assert new_pc in reqs


async def _retarget_beside_present_line(
    dut: Any, new_pc: int, retain: bool, *, source_ready: bool = True
) -> None:
    """Reach a permitted next-line hint exactly as the request redirects."""
    await _setup(dut)
    reqs: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=4, log=reqs))
    old_pc = DDR_BASE + 0x100
    dut.i_line_after_ok.value = 0
    _drive_pc(dut, old_pc)
    await _wait_window(dut, old_pc)
    assert int(dut.fill_busy_q.value) == 0
    assert reqs == [old_pc]

    # Register permission while the source line is present. Before its hint
    # can occupy a slot, redirect to a window with the selected parity.
    dut.i_line_after_ok.value = 1
    if not source_ready:
        dut.i_pipeline_stall.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 1
    _drive_pc(dut, new_pc)
    await Timer(1, unit="ns")
    assert bool(int(dut.want_fill.value) & 2) == retain
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    dut.i_pipeline_stall.value = 0
    await _wait_window(dut, new_pc)
    assert (old_pc + LINE_BYTES in reqs) == retain, reqs
    assert old_pc not in reqs[1:], reqs


@cocotb.test()
async def test_redirect_retains_next_line_in_spare_slot(dut: Any) -> None:
    """A cached hint may use the slot the new demand window does not need."""
    await _retarget_beside_present_line(dut, DDR_BASE + 0x200, retain=True)


@cocotb.test()
async def test_redirect_target_keeps_its_fill_slot(dut: Any) -> None:
    """An old next-line hint must not delay the redirect target's own line."""
    await _retarget_beside_present_line(dut, DDR_BASE + 0x220, retain=False)


@cocotb.test()
async def test_redirect_straddle_keeps_both_fill_slots(dut: Any) -> None:
    """A target crossing a line needs both slots before any old hint."""
    await _retarget_beside_present_line(dut, DDR_BASE + 0x21C, retain=False)


@cocotb.test()
async def test_redirect_without_ready_window_drops_hint(dut: Any) -> None:
    """An abandoned presentation cannot start another speculative fill."""
    await _retarget_beside_present_line(
        dut, DDR_BASE + 0x200, retain=False, source_ready=False
    )
