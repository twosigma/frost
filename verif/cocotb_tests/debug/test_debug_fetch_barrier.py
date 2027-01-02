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

"""Debug requests cross a fetch invalidation edge before reaching the CPU."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer


async def _cycle(dut: Any, **inputs: int) -> tuple[int, int, int]:
    await FallingEdge(dut.i_clk)
    for name, value in inputs.items():
        getattr(dut, name).value = value
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    return (
        int(dut.o_invalidate.value),
        int(dut.o_go_valid.value),
        int(dut.o_go_addr.value),
    )


async def _reset(dut: Any, pc: int = 0x100) -> None:
    dut.i_rst.value = 1
    dut.i_req_valid.value = 0
    dut.i_req_addr.value = 0
    dut.i_go_taken.value = 0
    dut.i_pc.value = pc
    dut.i_flush.value = 0
    dut.i_stall.value = 0
    dut.i_retarget.value = 0
    dut.i_line_req_ready.value = 0
    dut.i_line_resp_valid.value = 0
    dut.i_line_resp_error.value = 0
    dut.i_line_resp_id.value = 0
    dut.i_line_resp_rdata.value = 0
    for _ in range(3):
        assert await _cycle(dut) == (0, 0, 0)
    await _cycle(dut, i_rst=0)


async def _setup(dut: Any, pc: int = 0x100) -> None:
    Clock(dut.i_clk, 10, unit="ns").start()
    await _reset(dut, pc)


@cocotb.test()
async def test_invalidate_then_go_with_backpressure_and_no_replay(dut: Any) -> None:
    """Each request clears fetch first and keeps its target through acceptance."""
    await _setup(dut)
    for target in (0x17C08, 0x17C38, 0x1234ABCE):
        assert await _cycle(dut, i_req_valid=1, i_req_addr=target) == (1, 0, target)
        assert await _cycle(dut) == (0, 1, target)
        for value in range(8):
            assert await _cycle(dut, i_req_addr=value) == (0, 1, target)
        assert await _cycle(dut, i_go_taken=1) == (0, 0, target)
        for _ in range(4):
            assert await _cycle(dut, i_go_taken=0) == (0, 0, target)
        assert await _cycle(dut, i_req_valid=0) == (0, 0, target)


@cocotb.test()
async def test_withdrawal_before_and_after_release(dut: Any) -> None:
    """A requester can cancel while invalidating or while waiting for acceptance."""
    await _setup(dut)
    for release in (False, True):
        assert await _cycle(dut, i_req_valid=1, i_req_addr=0x17C08) == (1, 0, 0x17C08)
        if release:
            assert await _cycle(dut) == (0, 1, 0x17C08)
        await FallingEdge(dut.i_clk)
        dut.i_req_valid.value = 0
        await Timer(1, unit="ns")
        assert int(dut.o_go_valid.value) == 0
        for _ in range(3):
            assert (await _cycle(dut))[:2] == (0, 0)
    assert await _cycle(dut, i_req_valid=1, i_req_addr=0x17C38) == (1, 0, 0x17C38)
    assert await _cycle(dut) == (0, 1, 0x17C38)


@cocotb.test()
async def test_reset_in_each_request_phase(dut: Any) -> None:
    """Reset clears idle, invalidation, released and acknowledged requests."""
    await _setup(dut)
    for phase in range(4):
        await _cycle(dut, i_req_valid=0, i_go_taken=0)
        if phase >= 1:
            assert await _cycle(dut, i_req_valid=1, i_req_addr=0x17C08) == (
                1,
                0,
                0x17C08,
            )
        if phase >= 2:
            assert await _cycle(dut) == (0, 1, 0x17C08)
        if phase >= 3:
            assert await _cycle(dut, i_go_taken=1) == (0, 0, 0x17C08)
        for _ in range(3):
            assert await _cycle(dut, i_rst=1, i_go_taken=0) == (0, 0, 0)
        assert await _cycle(dut, i_rst=0, i_req_valid=1, i_req_addr=0x17C38) == (
            1,
            0,
            0x17C38,
        )
        assert await _cycle(dut) == (0, 1, 0x17C38)


def _line(word: int) -> int:
    return sum(word << (32 * index) for index in range(8))


async def _accept_fill(dut: Any, address: int = 0x100) -> int:
    for _ in range(50):
        if int(dut.o_line_req_valid.value):
            assert int(dut.o_line_req_addr.value) == address
            request_id = int(dut.o_line_req_id.value)
            await _cycle(dut, i_line_req_ready=1)
            await _cycle(dut, i_line_req_ready=0)
            return request_id
        await _cycle(dut)
    raise AssertionError("fetch did not request the target line")


async def _wait_instruction(dut: Any, word: int) -> None:
    for _ in range(50):
        if int(dut.o_instr_valid.value):
            assert int(dut.o_instr.value) == word | (word << 32)
            return
        await _cycle(dut)
    raise AssertionError("fetch did not publish the expected instruction")


async def _fresh_fill(dut: Any) -> None:
    for _ in range(6):
        await _cycle(dut)
        assert not int(dut.o_instr_valid.value), "pre-GO instructions survived"
    request_id = await _accept_fill(dut)
    await _cycle(
        dut,
        i_line_resp_valid=1,
        i_line_resp_id=request_id,
        i_line_resp_rdata=_line(0x00200093),
    )
    await _cycle(dut, i_line_resp_valid=0)
    await _wait_instruction(dut, 0x00200093)


@cocotb.test()
async def test_go_discards_inflight_fetch_response(dut: Any) -> None:
    """Responses on or after debug invalidation cannot publish old instructions."""
    await _setup(dut)
    for delay in (0, 4):
        await _reset(dut)
        request_id = await _accept_fill(dut)
        assert await _cycle(dut, i_req_valid=1, i_req_addr=0x100) == (1, 0, 0x100)
        if delay:
            assert await _cycle(dut) == (0, 1, 0x100)
            await _cycle(dut, i_go_taken=1)
            await _cycle(dut, i_go_taken=0, i_req_valid=0)
            for _ in range(delay):
                await _cycle(dut)
                assert not int(dut.o_instr_valid.value)
        assert await _cycle(
            dut,
            i_line_resp_valid=1,
            i_line_resp_id=request_id,
            i_line_resp_rdata=_line(0x00100093),
        ) == (0, int(delay == 0), 0x100)
        assert not int(dut.o_instr_valid.value)
        await _cycle(dut, i_go_taken=int(delay == 0), i_line_resp_valid=0)
        await _cycle(dut, i_go_taken=0, i_req_valid=0)
        await _fresh_fill(dut)


@cocotb.test()
async def test_go_clears_cached_instructions_before_release(dut: Any) -> None:
    """The target requires a fresh fill even when its old window is ready."""
    await _setup(dut)
    request_id = await _accept_fill(dut)
    await _cycle(
        dut,
        i_line_resp_valid=1,
        i_line_resp_id=request_id,
        i_line_resp_rdata=_line(0x00100093),
    )
    await _cycle(dut, i_line_resp_valid=0)
    await _wait_instruction(dut, 0x00100093)
    assert await _cycle(dut, i_req_valid=1, i_req_addr=0x100) == (1, 0, 0x100)
    assert await _cycle(dut) == (0, 1, 0x100)
    assert not int(dut.o_instr_valid.value), "GO released before the window cleared"
    await _cycle(dut, i_go_taken=1)
    await _cycle(dut, i_go_taken=0, i_req_valid=0)
    await _fresh_fill(dut)


@cocotb.test()
async def test_normal_fetch_rows(dut: Any) -> None:
    """Use both line parities and row bits, then replace a pair of lines."""
    await _setup(dut)
    for index in range(6):
        address = 0x100 + 32 * index
        word = 0x00100093 + (index << 20)
        if index:
            await _cycle(dut, i_pc=address)
        slot = await _accept_fill(dut, address)
        assert slot == index % 2
        await _cycle(
            dut,
            i_line_resp_valid=1,
            i_line_resp_id=slot,
            i_line_resp_rdata=_line(word),
        )
        assert not int(dut.o_instr_valid.value)
        await _cycle(dut, i_line_resp_valid=0)
        assert not int(dut.o_instr_valid.value)
        await _cycle(dut)
        assert int(dut.o_instr_valid.value)
        assert int(dut.o_instr.value) == _line(word) & ((1 << 64) - 1)

    # All four resident rows remain readable without another transaction.
    for index in (3, 4, 2, 5):
        await _cycle(dut, i_pc=0x100 + 32 * index)
        word = 0x00100093 + (index << 20)
        assert not int(dut.o_line_req_valid.value)
        assert int(dut.o_instr_valid.value)
        assert int(dut.o_instr.value) == _line(word) & ((1 << 64) - 1)


async def _accept_pair(dut: Any, address: int) -> None:
    """Both engines must hold each offered request until accepted."""
    for index in range(2):
        for _ in range(12):
            if int(dut.o_line_req_valid.value):
                break
            await _cycle(dut)
        for _ in range(2):
            assert int(dut.o_line_req_valid.value)
            assert int(dut.o_line_req_id.value) == (address // 32 + index) % 2
            assert int(dut.o_line_req_addr.value) == address + 32 * index
            await _cycle(dut, i_line_req_ready=0)
        await _cycle(dut, i_line_req_ready=1)


@cocotb.test()
@cocotb.parametrize(address=[0x100, 0x120], reverse=[False, True], stall=[-1, 0, 1, 2])
async def test_normal_pair(dut: Any, address: int, reverse: bool, stall: int) -> None:
    """Return both orders, including an odd-to-even crossing with different rows."""
    await _setup(dut, address + 28)
    await _accept_pair(dut, address)
    words = (0x00300093, 0x00400093)
    for index in range(3):
        offset = (index & 1) ^ int(reverse)
        await _cycle(
            dut,
            i_line_req_ready=0,
            i_line_resp_valid=int(index < 2),
            i_line_resp_id=(address // 32 + offset) % 2,
            i_line_resp_rdata=_line(words[offset]) if index < 2 else 0,
            i_stall=int(stall == index),
        )
        assert not int(dut.o_instr_valid.value)
        assert not int(dut.o_line_req_valid.value)
    await _cycle(dut, i_stall=0)
    assert int(dut.o_instr_valid.value)
    assert int(dut.o_instr.value) == (words[1] << 32) | words[0]


@cocotb.test()
@cocotb.parametrize(first=[0, 1])
async def test_normal_cancel_pair(dut: Any, first: int) -> None:
    """One fence cancels a write to one half and a reply to the other."""
    await _setup(dut, 0x13C)
    await _accept_pair(dut, 0x120)
    for fresh in (False, True):
        for slot in (first, 1 - first):
            await _cycle(
                dut,
                i_line_req_ready=0,
                i_line_resp_valid=1,
                i_line_resp_id=slot,
                i_line_resp_rdata=_line((0x00500093 + (slot << 20)) if fresh else 0x13),
                i_flush=int(not fresh and slot != first),
            )
            assert not int(dut.o_instr_valid.value)
        await _cycle(dut, i_line_resp_valid=0, i_flush=0)
        assert not int(dut.o_instr_valid.value)
        if not fresh:
            await _accept_pair(dut, 0x120)
    await _cycle(dut)
    assert int(dut.o_instr_valid.value)
    assert int(dut.o_instr.value) == (0x00500093 << 32) | 0x00600093


@cocotb.test()
@cocotb.parametrize(edge=[-1, 0, 1], error=[False, True])
async def test_normal_fence(dut: Any, edge: int, error: bool) -> None:
    """Drop good data and faults before receipt, at receipt or on the write."""
    await _setup(dut)
    slot = await _accept_fill(dut)
    for position in (-1, 0, 1, 2):
        await _cycle(
            dut,
            i_line_resp_valid=int(position == 0),
            i_line_resp_error=int(position == 0 and error),
            i_line_resp_id=slot,
            i_line_resp_rdata=_line(0x00100093),
            i_flush=int(position == edge),
        )
        assert not int(dut.o_instr_valid.value)
    await _fresh_fill(dut)


@cocotb.test()
async def test_normal_reset_full(dut: Any) -> None:
    """Clear a full stage even with a response present over reset."""
    await _setup(dut)
    slot = await _accept_fill(dut)
    await _cycle(
        dut,
        i_line_resp_valid=1,
        i_line_resp_id=slot,
        i_line_resp_rdata=_line(0x00100093),
    )
    await _cycle(dut, i_rst=1)
    await _cycle(dut, i_rst=0, i_line_resp_valid=0)
    await _fresh_fill(dut)


@cocotb.test()
@cocotb.parametrize(redirect=[False, True])
async def test_normal_fault(dut: Any, redirect: bool) -> None:
    """Retain the original demand error unless a redirect abandons it."""
    await _setup(dut)
    slot = await _accept_fill(dut)
    await _cycle(dut, i_line_resp_valid=1, i_line_resp_error=1, i_line_resp_id=slot)
    await _cycle(
        dut, i_line_resp_valid=0, i_line_resp_error=0, i_retarget=int(redirect)
    )
    assert not int(dut.o_instr_valid.value)
    await _cycle(dut, i_retarget=0)
    if redirect:
        await _fresh_fill(dut)
    else:
        assert int(dut.o_instr_valid.value)
        assert int(dut.o_served_fault0.value)
