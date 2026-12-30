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

"""Exercise instruction-cache hits and ownership without victim-copy staging."""

from typing import Any
import cocotb
from cocotb.triggers import FallingEdge
from cocotb_tests.predecode import test_fetch_provider as provider_base
from config import pma_cached_limit
from cocotb_tests.predecode.test_fetch_provider import (
    DDR_BASE,
    LINE_BYTES,
    _drive_pc,
    _line_at,
    _line_slave,
    _setup,
    _wait_window,
)
from cocotb_tests.predecode.test_fetch_provider_errors import wait_fault


def cache_alias_stride(dut: Any) -> int:
    """Return the byte spacing of lines that share a direct-cache index."""
    return LINE_BYTES * len(dut.vs_valid_q.value)


async def redirect(
    dut: Any,
    pc: int,
    *,
    line_after_ok: bool | None = None,
    xret: bool = False,
) -> None:
    """Retarget the served-window identity exactly as the core does."""
    await FallingEdge(dut.i_clk)
    _drive_pc(dut, pc)
    if line_after_ok is not None:
        dut.i_line_after_ok.value = int(line_after_ok)
    dut.i_retarget.value = 1
    dut.i_xret_retarget.value = int(xret)
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    dut.i_xret_retarget.value = 0


@cocotb.test()
@cocotb.parametrize(parity=[0, 1], stalled=[False, True])
async def abandoned_ask_starts_no_fill(dut: Any, parity: int, stalled: bool) -> None:
    """Prevent an idle window from refilling its old lines across clear and redirect."""
    await _setup(dut)
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, 4, requests))
    old_pc = DDR_BASE + 0x100 + parity * LINE_BYTES
    new_pc = old_pc + 0x200
    await redirect(dut, old_pc)
    await _wait_window(dut, old_pc)
    for _ in range(30):
        await FallingEdge(dut.i_clk)
    assert not int(dut.fill_busy_q.value)
    requests.clear()
    dut.i_pipeline_stall.value = int(stalled)
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    assert not int(dut.fill_busy_q.value)
    dut.i_invalidate.value = 0
    dut.i_retarget.value = 1
    _drive_pc(dut, new_pc)
    await FallingEdge(dut.i_clk)
    assert not int(dut.fill_busy_q.value)
    dut.i_retarget.value = 0
    dut.i_pipeline_stall.value = 0
    await _wait_window(dut, new_pc)
    assert old_pc not in requests
    assert old_pc + LINE_BYTES not in requests
    assert new_pc in requests


async def respond(dut: Any, request_id: int, pc: int, *, error: bool = False) -> None:
    """Return one accepted line request on the next active edge."""
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_rdata.value = _line_at(pc)
    dut.i_line_resp_error.value = int(error)
    dut.i_line_resp_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_line_resp_valid.value = 0
    dut.i_line_resp_error.value = 0


@cocotb.test()
@cocotb.parametrize(parity=[0, 1], response=["before", "during", "after"])
async def accepted_cached_branch_abandons_prefetch_error(
    dut: Any, parity: int, response: str
) -> None:
    """Release speculative errors across accepted steering and response races."""
    await _setup(dut)
    first = DDR_BASE + 0x100 + parity * LINE_BYTES
    failed = first + LINE_BYTES
    target = failed + 0x200
    dut.i_line_after_ok.value = 0
    await redirect(dut, target)
    target_id = await accept_request(dut, target)
    await respond(dut, target_id, target)
    await _wait_window(dut, target)
    # Enable prefetch with the new ask so setup never starts the old target's
    # next-line fill before the redirect, even without redirect suppression.
    await redirect(dut, first, line_after_ok=True)
    first_id = await accept_request(dut, first)
    failed_id = await accept_request(dut, failed)
    await respond(dut, first_id, first)
    await _wait_window(dut, first)
    await FallingEdge(dut.i_clk)
    if response == "before":
        await respond(dut, failed_id, failed, error=True)
        assert int(dut.slot_error_q.value) & (1 << failed_id)
    dut.i_line_after_ok.value = 0
    # F0 steering after acceptance is ordinary progress, without i_retarget.
    assert int(dut.accepted_prev_q.value)
    _drive_pc(dut, target)
    if response == "during":
        await respond(dut, failed_id, failed, error=True)
    await _wait_window(dut, target)
    if response == "after":
        await respond(dut, failed_id, failed, error=True)
    assert int(dut.accepted_prev_q.value)
    _drive_pc(dut, failed)
    retry_id = await accept_request(dut, failed, reject_fault=True)
    await respond(dut, retry_id, failed)
    await _wait_window(dut, failed)
    assert not int(dut.o_served_fault0.value), "abandoned prefetch error was replayed"


async def accept_request(dut: Any, pc: int, *, reject_fault: bool = False) -> int:
    """Accept one fill while keeping its response under test control."""
    for _ in range(100):
        await FallingEdge(dut.i_clk)
        if (
            reject_fault
            and int(dut.o_instr_valid.value)
            and int(dut.o_served_word.value) == pc >> 2
        ):
            assert not int(dut.o_served_fault0.value), (
                "abandoned prefetch error was replayed instead of retrying memory"
            )
        if int(dut.o_line_req_valid.value):
            assert int(dut.o_line_req_addr.value) == pc
            request_id = int(dut.o_line_req_id.value)
            dut.i_line_req_ready.value = 1
            await FallingEdge(dut.i_clk)
            dut.i_line_req_ready.value = 0
            return request_id
    raise AssertionError("fill request never issued")


@cocotb.test()
@cocotb.parametrize(parity=[0, 1], retarget=[False, True])
async def live_error_survives_stall_and_response_retarget(
    dut: Any, parity: int, retarget: bool
) -> None:
    """Keep a demanded fault through a stall and a same-address response redirect."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    pc = DDR_BASE + 0x400 + parity * LINE_BYTES
    await redirect(dut, pc)
    request_id = await accept_request(dut, pc)
    dut.i_pipeline_stall.value = 1
    dut.i_retarget.value = int(retarget)
    await respond(dut, request_id, pc, error=True)
    dut.i_retarget.value = 0
    for _ in range(5):
        await FallingEdge(dut.i_clk)
        assert int(dut.slot_valid_q.value) & (1 << request_id)
        assert int(dut.slot_error_q.value) & (1 << request_id)
        assert not int(dut.o_line_req_valid.value)
    dut.i_pipeline_stall.value = 0
    await wait_fault(dut, pc, 1, 1)
    await redirect(dut, pc)
    retry_id = await accept_request(dut, pc)
    await respond(dut, retry_id, pc)
    await _wait_window(dut, pc)
    assert not int(dut.o_served_fault0.value)


async def response_during_clear(
    dut: Any, *, reset: bool, stalled: bool = False
) -> None:
    """Check that a coincident clear hides payload until a fresh fill completes."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    pc = DDR_BASE + 0x200
    await redirect(dut, pc)
    request_id = await accept_request(dut, pc)
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_rdata.value = (1 << 256) - 1
    dut.i_line_resp_valid.value = 1
    dut.i_pipeline_stall.value = int(stalled)
    clear = dut.i_rst if reset else dut.i_invalidate
    clear.value = 1
    await FallingEdge(dut.i_clk)
    clear.value = 0
    dut.i_line_resp_valid.value = 0
    for _ in range(10):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_instr_valid.value), "cleared response became visible"
    dut.i_pipeline_stall.value = 0
    log: list[int] = []
    cocotb.start_soon(_line_slave(dut, 5, log))
    await _wait_window(dut, pc)
    assert log == [pc], "fetch must obtain a fresh line after the clear"


@cocotb.test()
@cocotb.parametrize(stalled=[False, True])
async def invalidate_wins_over_coincident_response(dut: Any, stalled: bool) -> None:
    """Discard a coincident response, including while fetch is stalled."""
    await response_during_clear(dut, reset=False, stalled=stalled)


@cocotb.test()
async def reset_wins_over_coincident_response(dut: Any) -> None:
    """Discard a response on the reset edge, including its predecode."""
    await response_during_clear(dut, reset=True)


@cocotb.test()
async def failed_conflicting_fill_preserves_valid_line(dut: Any) -> None:
    """Check that a failed fill preserves a valid line at the same cache index."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    first = DDR_BASE + 0x100
    await redirect(dut, first)
    request_id = await accept_request(dut, first)
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_rdata.value = _line_at(first)
    dut.i_line_resp_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_line_resp_valid.value = 0
    await _wait_window(dut, first)
    other = first + cache_alias_stride(dut)
    await redirect(dut, other)
    request_id = await accept_request(dut, other)
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_rdata.value = (1 << 256) - 1
    dut.i_line_resp_error.value = 1
    dut.i_line_resp_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_line_resp_valid.value = 0
    dut.i_line_resp_error.value = 0
    await redirect(dut, first)
    await _wait_window(dut, first)
    for _ in range(10):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_line_req_valid.value), "valid line was lost on an error"


@cocotb.test()
async def fault_window_preserves_payload_after_coincident_invalidation(
    dut: Any,
) -> None:
    """Fault-window metadata reflects the last successful write at its index."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    first = DDR_BASE + 0x100
    other = first + cache_alias_stride(dut)
    await redirect(dut, first)
    request_id = await accept_request(dut, first)
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_rdata.value = _line_at(first)
    dut.i_line_resp_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_line_resp_valid.value = 0
    await _wait_window(dut, first)
    fields = (
        "o_instr",
        "o_instr_sideband",
        "o_pc_metadata_by_parity",
        "o_pc_pairability_by_parity",
        "o_slot2_start_valid_lo_by_parity",
        "o_instr_bank_sel_r",
    )
    payload = {field: int(getattr(dut, field).value) for field in fields}
    await redirect(dut, other)
    request_id = await accept_request(dut, other)
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_rdata.value = (1 << 256) - 1
    dut.i_line_resp_valid.value = 1
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0
    dut.i_line_resp_valid.value = 0
    request_id = await accept_request(dut, other)
    dut.i_line_resp_id.value = request_id
    dut.i_line_resp_error.value = 1
    dut.i_line_resp_valid.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_line_resp_valid.value = 0
    dut.i_line_resp_error.value = 0
    await wait_fault(dut, other, 1, 1)
    for field, expected in payload.items():
        assert int(getattr(dut, field).value) == expected, field


@cocotb.test()
async def hits_conflicts_and_straddles_keep_correct_data(dut: Any) -> None:
    """Reuse cached lines, then replace the same index with a different tag."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    log: list[int] = []
    cocotb.start_soon(_line_slave(dut, 11, log, accept_gap=3))
    first = DDR_BASE + 0x100
    other = first + cache_alias_stride(dut)
    for pc in (first, first + 28, first + 128, first + 4):
        await redirect(dut, pc)
        await _wait_window(dut, pc)
    before = len(log)
    await redirect(dut, first + 8)
    await _wait_window(dut, first + 8)
    assert len(log) == before
    await redirect(dut, other)
    await _wait_window(dut, other)
    await redirect(dut, first)
    await _wait_window(dut, first)
    assert log.count(first) == 2


@cocotb.test()
async def invalidate_discards_late_fill_and_forces_refetch(dut: Any) -> None:
    """Prevent a delayed pre-fence response from reinstalling an executable line."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    log: list[int] = []
    pending: list[tuple[int, int]] = []
    pc = DDR_BASE + 0x200
    cocotb.start_soon(_line_slave(dut, 29, log, accept_gap=4, inflight=pending))
    await redirect(dut, pc)
    for _ in range(100):
        await FallingEdge(dut.i_clk)
        if pending:
            break
    assert pending
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0
    await _wait_window(dut, pc)
    assert log.count(pc) >= 2
    before = len(log)
    dut.i_invalidate.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0
    await _wait_window(dut, pc)
    assert len(log) > before


@cocotb.test()
async def prefetch_stops_at_configured_executable_limit(dut: Any) -> None:
    """Contiguous translation cannot authorize a read beyond the PMA region.

    The region ends at the top of the 1 GiB of DDR, or with RVY at the base of
    the tag table that takes its top 1/128.
    """
    await _setup(dut)
    log: list[int] = []
    cocotb.start_soon(_line_slave(dut, 5, log))
    limit = pma_cached_limit(30)
    pc = limit - 0x20
    await redirect(dut, pc)
    await _wait_window(dut, pc)
    for _ in range(30):
        await FallingEdge(dut.i_clk)
    assert log and all(DDR_BASE <= address < limit for address in log)


@cocotb.test()
async def every_word_position_and_line_crossing(dut: Any) -> None:
    """Check data and all predecode views for both parities at every offset."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    log: list[int] = []
    cocotb.start_soon(_line_slave(dut, 7, log, accept_gap=2))
    first = DDR_BASE + 0xFE0
    for base in (first, first + cache_alias_stride(dut), first):
        for offset in range(0, 64, 4):
            await redirect(dut, base + offset)
            await _wait_window(dut, base + offset)


@cocotb.test()
@cocotb.parametrize(spacing=[0x800, 0x1000])
async def characterize_alias_spacing(dut: Any, spacing: int) -> None:
    """Count refills for alternating lines at the two candidate index periods."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, 3, requests))
    first = DDR_BASE + 0x100
    for _ in range(3):
        for pc in (first, first + spacing):
            await redirect(dut, pc)
            await _wait_window(dut, pc)
    lines = len(dut.vs_valid_q)
    expected = 6 if (spacing // LINE_BYTES) % lines == 0 else 2
    assert len(requests) == expected
    dut._log.info(
        "Direct cache: %d lines, spacing %#x, fills %d", lines, spacing, len(requests)
    )


@cocotb.test()
async def every_index_retains_its_line(dut: Any) -> None:
    """Fill every index, reuse all entries, then replace only the wrapped index."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, 3, requests))
    lines = len(dut.vs_valid_q)
    for _ in range(2):
        for index in range(lines):
            pc = DDR_BASE + index * LINE_BYTES
            await redirect(dut, pc)
            await _wait_window(dut, pc)
    assert len(requests) == lines
    wrapped = DDR_BASE + lines * LINE_BYTES
    await redirect(dut, wrapped)
    await _wait_window(dut, wrapped)
    for index in range(1, lines):
        pc = DDR_BASE + index * LINE_BYTES
        await redirect(dut, pc)
        await _wait_window(dut, pc)
    assert len(requests) == lines + 1
    await redirect(dut, DDR_BASE)
    await _wait_window(dut, DDR_BASE)
    assert len(requests) == lines + 2


@cocotb.test()
@cocotb.parametrize(parity=[0, 1], fault=[False, True], return_hint=[False, True])
async def return_demand_behind_unrelated_fill(
    dut: Any, parity: int, fault: bool, return_hint: bool
) -> None:
    """Check return demand priority and preserve ordinary refill policy."""
    await _setup(dut)
    source = DDR_BASE + 0x200 + (parity ^ 1) * LINE_BYTES
    blocker = source + LINE_BYTES
    target = DDR_BASE + 0x400 + parity * LINE_BYTES
    requests: list[int] = []
    responses: list[tuple[int, int]] = []
    inflight: list[tuple[int, int]] = []
    errors = {target} if fault else set()
    original_line = provider_base._line_at

    def source_line(line_addr: int, line_bytes: int = LINE_BYTES) -> int:
        value = original_line(line_addr, line_bytes)
        if line_addr == source:
            # Only the return instruction changes; all addresses and delays
            # are identical in the ordinary-policy negative comparison.
            instruction = 0x30200073 if return_hint else 0x00000013
            value = (value & ~0xFFFFFFFF) | instruction
        return value

    provider_base._line_at = source_line
    slave = cocotb.start_soon(
        _line_slave(
            dut,
            4,
            requests,
            latencies=(4, 80),
            inflight=inflight,
            responses=responses,
            errors=errors,
        )
    )
    try:
        await redirect(dut, source)
        for _ in range(100):
            await FallingEdge(dut.i_clk)
            if (
                int(dut.o_instr_valid.value)
                and int(dut.o_served_word.value) == source >> 2
            ):
                break
        else:
            raise AssertionError("source window never presented")
        assert int(dut.o_instr.value) & 0xFFFFFFFF == (
            0x30200073 if return_hint else 0x00000013
        )
        cocotb.log.info(
            "return-source hint=%s seen=%s published=%s priority=%s",
            return_hint,
            int(dut.xret_seen_q.value),
            int(dut.published_xret.value),
            int(dut.xret_refill_priority_q.value),
        )
        assert requests[:2] == [source, blocker]
        assert any(addr == blocker for _, addr in inflight)
        assert not any(addr == blocker for _, addr in responses)
        await redirect(dut, target, xret=True)
        cocotb.log.info(
            "return-target hint=%s seen=%s published=%s priority=%s borrow=%s ask=%x",
            return_hint,
            int(dut.xret_seen_q.value),
            int(dut.published_xret.value),
            int(dut.xret_refill_priority_q.value),
            int(dut.borrow_demand.value),
            int(dut.ask_pa0_q.value),
        )
        if fault:
            await wait_fault(dut, target, 1, 1)
        else:
            await _wait_window(dut, target)
        blocker_done = any(addr == blocker for _, addr in responses)
        assert blocker_done != return_hint, (
            f"return_hint={return_hint}, blocker_done={blocker_done}, "
            f"requests={requests}, responses={responses}"
        )
        target_ids = [rid for rid, addr in responses if addr == target]
        assert target_ids == [parity ^ int(return_hint)]
        assert requests.count(target) == 1
        if fault:
            for _ in range(100):
                await FallingEdge(dut.i_clk)
                assert int(dut.o_instr_valid.value)
                assert int(dut.o_served_fault0.value)
                assert int(dut.o_served_word.value) == target >> 2
            assert requests.count(target) == 1
            # A borrowed engine's error belongs to the target's physical
            # line, and expires when accepted steering abandons that line.
            errors.clear()
            away = target + 4 * LINE_BYTES
            await redirect(dut, away)
            await _wait_window(dut, away)
            await redirect(dut, target)
            await _wait_window(dut, target)
            assert requests.count(target) == 2
        for _ in range(100):
            await FallingEdge(dut.i_clk)
        assert requests.count(target) == (2 if fault else 1)
    finally:
        slave.cancel()
        provider_base._line_at = original_line


@cocotb.test()
@cocotb.parametrize(
    parity=[0, 1],
    opcode=[0x30200073, 0x10200073, 0x7B200073],
)
async def intervening_retarget_preserves_xret_hint(
    dut: Any, parity: int, opcode: int
) -> None:
    """Leave the xRET hint intact across non-xRET retargets and spend it on xRET."""
    await _setup(dut)
    source = DDR_BASE + 0x200 + (parity ^ 1) * LINE_BYTES
    blocker = source + LINE_BYTES
    intervening = DDR_BASE + 0x300 + parity * LINE_BYTES
    target = DDR_BASE + 0x400 + parity * LINE_BYTES
    requests: list[int] = []
    responses: list[tuple[int, int]] = []
    inflight: list[tuple[int, int]] = []
    original_line = provider_base._line_at

    def source_line(line_addr: int, line_bytes: int = LINE_BYTES) -> int:
        value = original_line(line_addr, line_bytes)
        if line_addr == source:
            value = (value & ~0xFFFFFFFF) | opcode
        return value

    provider_base._line_at = source_line
    slave = cocotb.start_soon(
        _line_slave(
            dut,
            4,
            requests,
            latencies=(4, 80),
            inflight=inflight,
            responses=responses,
        )
    )
    try:
        await redirect(dut, source)
        for _ in range(100):
            await FallingEdge(dut.i_clk)
            if (
                int(dut.o_instr_valid.value)
                and int(dut.o_served_word.value) == source >> 2
            ):
                break
        else:
            raise AssertionError("source window never presented")
        assert int(dut.o_instr.value) & 0xFFFFFFFF == opcode
        assert requests[:2] == [source, blocker]
        assert any(addr == blocker for _, addr in inflight)
        assert not any(addr == blocker for _, addr in responses)

        # Intervening non-xRET retarget must not arm priority or consume the hint.
        await redirect(dut, intervening, xret=False)
        assert int(dut.xret_seen_q.value) == 1
        assert int(dut.xret_refill_priority_q.value) == 0
        for _ in range(4):
            await FallingEdge(dut.i_clk)
            assert int(dut.xret_seen_q.value) == 1
            assert int(dut.xret_refill_priority_q.value) == 0
            assert not int(dut.borrow_demand.value)
        assert intervening not in requests

        # The xRET retarget spends the preserved hint and borrows the idle engine.
        await redirect(dut, target, xret=True)
        assert int(dut.xret_seen_q.value) == 0
        assert int(dut.xret_refill_priority_q.value) == 1
        await _wait_window(dut, target)
        assert not any(addr == blocker for _, addr in responses)
        target_ids = [rid for rid, addr in responses if addr == target]
        assert target_ids == [parity ^ 1]
        assert requests.count(target) == 1
    finally:
        slave.cancel()
        provider_base._line_at = original_line
