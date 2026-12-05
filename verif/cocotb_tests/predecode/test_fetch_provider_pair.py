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

"""Keep published bytes and faults with their complete fetch request identity."""

import os
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, Timer

from cocotb_tests.predecode.test_fetch_provider import (
    DDR_BASE,
    TIMEOUT,
    _check_window,
    _drive_pc,
    _line_slave,
    _setup,
    _wait_window,
    _word_at,
)


def _base(dut: Any) -> int:
    """Select the executable tier for the registered 8-byte or 32-byte provider."""
    return 0 if len(dut.i_line_resp_rdata) == 64 else DDR_BASE


def _faults(dut: Any, value: int) -> None:
    """Drive both translation fault flags and their page-fault classifications."""
    dut.i_fault0.value = value
    dut.i_fault0_page.value = value
    dut.i_fault1.value = value
    dut.i_fault1_page.value = value


async def _installed_response(
    dut: Any, responses: list[tuple[int, int]], pa: int
) -> None:
    """Stop after the requested fill installs, before its window can publish."""
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        if any(addr == pa for _, addr in responses):
            await FallingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            assert not int(dut.o_instr_valid.value)
            assert int(dut.window_ready.value)
            return
    raise AssertionError("requested fill never installed")


async def _clean_publication(dut: Any, va: int, pa: int) -> None:
    """Validate the first publication, including an unwanted stale fault or data."""
    for _ in range(TIMEOUT):
        await Timer(1, unit="ns")
        if int(dut.o_instr_valid.value):
            assert int(dut.o_served_word.value) == va >> 2
            assert not int(dut.o_served_fault0.value), "stale word-zero fault"
            assert not int(dut.o_served_fault1.value), "stale word-one fault"
            assert not int(dut.o_served_fault0_page.value)
            assert not int(dut.o_served_fault1_page.value)
            _check_window(dut, pa)
            return
        await FallingEdge(dut.i_clk)
    raise AssertionError("replacement translation never published")


@cocotb.test()
@cocotb.parametrize(target_offset=[4, 8])
async def unresolved_after_accept(dut: Any, target_offset: int) -> None:
    """Keep request identity when acceptance steers during invalid translation.

    The next translation must publish bytes under its own virtual tag, even
    without a later redirect or invalidate. Include equal word parity so a
    parity-only identity check cannot hide an entire wrong word address.
    """
    await _setup(dut)
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, latency=5, log=requests))
    old_pc = _base(dut) + 0x1000
    target = _base(dut) + 0x2000 + target_offset
    _drive_pc(dut, old_pc)
    await _wait_window(dut, old_pc)

    # A saved F1 request can accept the resident window after the live IMMU
    # result becomes invalid. Acceptance refreshes the physical valid bit.
    dut.i_pa_valid.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.accepted_prev_q.value) == 1
    assert not int(dut.o_instr_valid.value)
    _drive_pc(dut, target)
    await Timer(1, unit="ns")
    assert not int(dut.retarget_now.value)
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_instr_valid.value)

    # Translation resolves before any fence or redirect can repair identity.
    dut.i_pa_valid.value = 1
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        if int(dut.o_instr_valid.value):
            served = int(dut.o_served_word.value) << 2
            dut._log.info(
                "published tag=%#x target=%#x bytes=%016x",
                served,
                target,
                int(dut.o_instr.value),
            )
            _check_window(dut, served)
            assert served == target
            return
    raise AssertionError("resolved target never published")


@cocotb.test()
async def invalidate_during_resteer_makes_progress(dut: Any) -> None:
    """Complete a fetch when a resteer invalidates an already valid window.

    Model F0 launching the live PC on a valid cycle and F1 retrying a served
    tag mismatch. An uncached resteer also invalidates the provider. Leaving
    validity high on that edge launches a request whose translation is then
    cleared; resampling the advanced PC loses that request on every retry.
    """
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, 5, requests))
    target = _base(dut) + 0x1100
    _drive_pc(dut, target + 8)
    await _wait_window(dut, target + 8)

    pc = target
    f1_pc: int | None = None
    collapsed_pc: int | None = None
    retarget = True
    retries = 0
    for _ in range(200):
        _drive_pc(dut, pc)
        dut.i_retarget.value = int(retarget)
        dut.i_invalidate.value = int(retarget)
        await Timer(1, unit="ns")
        retarget = False
        if int(dut.o_instr_valid.value):
            served = int(dut.o_served_word.value) << 2
            owed = f1_pc if f1_pc is not None else collapsed_pc
            if served == owed:
                assert served == target
                _check_window(dut, target)
                return
            if f1_pc is not None:
                # F1 redirects to its missing request and clears its slot.
                pc = f1_pc
                f1_pc = None
                collapsed_pc = None
                retarget = True
                retries += 1
            else:
                # F0 advances while F1 records the request just launched.
                f1_pc = pc
                pc += 8
                collapsed_pc = None
        elif f1_pc is None:
            collapsed_pc = pc
        await FallingEdge(dut.i_clk)
    raise AssertionError(
        f"fetch retry loop: target={target:#x}, retries={retries}, "
        f"last reads={[hex(addr) for addr in requests[-8:]]}"
    )


@cocotb.test()
async def same_va_translation_retarget(dut: Any) -> None:
    """Replace a filled translated page with Bare bytes at the same virtual PC."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    va = _base(dut) + 0x2000
    old_pa = _base(dut) + (0x01000000 if _base(dut) else 0x10000)
    requests: list[int] = []
    responses: list[tuple[int, int]] = []
    cocotb.start_soon(_line_slave(dut, 5, requests, responses=responses))
    _drive_pc(dut, va)
    dut.i_pa0.value = old_pa
    dut.i_pa1.value = old_pa + 4
    await _installed_response(dut, responses, old_pa)

    # A trap has already cleared F1. Its following retarget has the same VA
    # and a ready Bare translation, so F1 can arm for this very next window.
    _drive_pc(dut, va)
    dut.i_retarget.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    await _clean_publication(dut, va, va)
    assert va in requests


@cocotb.test()
@cocotb.parametrize(delayed_translation=[False, True])
async def invalidate_translation_fault(dut: Any, delayed_translation: bool) -> None:
    """Expire a saved page fault before a same-VA translation becomes usable."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    va = _base(dut) + 0x2000
    requests: list[int] = []
    cocotb.start_soon(_line_slave(dut, 5, requests))
    _drive_pc(dut, va)
    _faults(dut, 1)
    dut.i_pipeline_stall.value = 1
    dut.i_retarget.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    for _ in range(2):
        await FallingEdge(dut.i_clk)
    assert int(dut.ask_pa_valid_q.value)
    assert int(dut.ask_fault0_q.value)
    assert int(dut.ask_fault1_q.value)
    assert not int(dut.o_instr_valid.value)

    dut.i_invalidate.value = 1
    dut.i_pa_valid.value = 0
    _faults(dut, 0)
    dut.i_pipeline_stall.value = 0
    await FallingEdge(dut.i_clk)
    dut.i_invalidate.value = 0
    if delayed_translation:
        # The saved fault must also expire when a walk has not resolved yet,
        # independently of the later retarget's publication veto.
        for _ in range(2):
            await FallingEdge(dut.i_clk)
            assert not int(dut.o_instr_valid.value), "invalidated fault republished"
    dut.i_pa_valid.value = 1
    dut.i_retarget.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    await _clean_publication(dut, va, va)


@cocotb.test(skip=os.environ.get("FROST_FETCH_RESPONSE_ERRORS") != "1")
@cocotb.parametrize(published_fault=[False, True])
async def bus_error_same_va_retry(dut: Any, published_fault: bool) -> None:
    """Retry a failed line before or after its fault reaches publication."""
    await _setup(dut)
    dut.i_line_after_ok.value = 0
    va = _base(dut) + 0x2000
    requests: list[int] = []
    responses: list[tuple[int, int]] = []
    errors = {va}
    cocotb.start_soon(_line_slave(dut, 5, requests, responses=responses, errors=errors))
    _drive_pc(dut, va)
    await _installed_response(dut, responses, va)
    if published_fault:
        await FallingEdge(dut.i_clk)
        assert int(dut.o_instr_valid.value)
        assert int(dut.o_served_fault0.value)
    errors.clear()
    dut.i_retarget.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_retarget.value = 0
    assert not int(dut.o_instr_valid.value), "retry reused a failed line"
    await _clean_publication(dut, va, va)
    assert requests.count(va) >= 2
    assert sum(addr == va for _, addr in responses) >= 2


@cocotb.test()
@cocotb.parametrize(
    required=(False, True),
    word1_error=(False, True)
    if os.environ.get("FROST_FETCH_RESPONSE_ERRORS") == "1"
    else (False,),
)
async def boundary_width_stays_with_held_pair(
    dut: Any, required: bool, word1_error: bool
) -> None:
    """Hold request width through an early word-0 fill and a late word-1 response."""
    await _setup(dut)
    line_bytes = len(dut.i_line_resp_rdata) // 8
    pc = _base(dut) + 0x101C
    next_line = ((pc + 4) // line_bytes) * line_bytes
    requests: list[int] = []
    responses: list[tuple[int, int]] = []
    cocotb.start_soon(
        _line_slave(
            dut,
            latency=4,
            log=requests,
            latencies=(4, 20),
            responses=responses,
            errors={next_line} if word1_error else set(),
        )
    )
    dut.i_need_word1.value = int(required)
    _drive_pc(dut, pc)
    changed_live_hint = False
    for _ in range(TIMEOUT):
        await FallingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        if int(dut.o_instr_valid.value):
            assert changed_live_hint
            assert int(dut.o_served_word.value) == pc >> 2
            assert not int(dut.o_served_fault0.value)
            assert int(dut.o_instr.value) & 0xFFFF_FFFF == _word_at(pc)
            assert bool(int(dut.o_instr_word1_ready.value)) is required
            if required:
                assert any(address == next_line for _, address in responses)
                assert bool(int(dut.o_served_fault1.value)) is word1_error
                if not word1_error:
                    assert int(dut.o_instr.value) >> 32 == _word_at(pc + 4)
            else:
                assert not any(address == next_line for _, address in responses)
            return
        if int(dut.ask_pa_valid_q.value) and int(dut.ask_pa0_q.value) == pc:
            assert int(dut.ask_need_word1_q.value) == int(required)
            if not changed_live_hint:
                # The live hint changes without changing the held transaction.
                dut.i_need_word1.value = int(not required)
                changed_live_hint = True
    raise AssertionError("held boundary request never published")
