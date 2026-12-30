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

"""Test debug_module's DMI interface (hw/rtl/cpu_and_mem/debug/debug_module.sv).

Each uncancelled request requires one answer on the next cycle or after
system reset ends. The transport holds its payload through the answer or
cancellation. GO tests drive the hart and slice-writer handshakes to check
registered requests, target alignment, acknowledgement and cancellation.
Slice requests exercise writer backpressure and overlapping program-buffer
writes. Check instruction words and addresses on activation and for
supported GPR transfers before releasing GO.
"""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from cocotb_tests.debug.jtag_dtm import (
    CSR_DDATA,
    INSN_EBREAK,
    INSN_NOP,
    csrr,
    csrw,
)
from config import RVY
from models.rvy_cap_model import ROOT_META as _ROOT_META

DM_DATA0 = 0x04
DM_DATA_COUNT = 11 if RVY else 2
DM_DMCONTROL = 0x10
DM_DMSTATUS = 0x11
OP_READ, OP_WRITE = 1, 2
STATUS_OK = 0


async def _setup(dut: Any) -> None:
    Clock(dut.i_clk, 10, unit="ns").start()
    for sig in (
        dut.i_dmi_req_valid,
        dut.i_dmi_cancel,
        dut.i_store_valid,
        dut.i_store_addr,
        dut.i_store_data,
        dut.i_store_strb,
        dut.i_dmi_req_op,
        dut.i_dmi_req_addr,
        dut.i_dmi_req_data,
        dut.i_data_we,
        dut.i_data_wdata,
        dut.i_debug_mode,
        dut.i_parked,
        dut.i_cmd_err,
        dut.i_go_taken,
        dut.i_core_in_reset,
        dut.i_hart_fatal_stop,
        dut.i_slice_overflow,
    ):
        sig.value = 0
    dut.i_slice_req_ready.value = 1
    dut.i_slice_all_done.value = 1
    dut.i_rst.value = 1
    dut.i_power_on_rst.value = 1
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_power_on_rst.value = 0


async def _present(dut: Any, op: int, addr: int, data: int = 0) -> None:
    """Pulse one request's valid for one cycle; the payload stays until the answer."""
    await FallingEdge(dut.i_clk)
    dut.i_dmi_req_valid.value = 1
    dut.i_dmi_req_op.value = op
    dut.i_dmi_req_addr.value = addr
    dut.i_dmi_req_data.value = data
    await FallingEdge(dut.i_clk)
    dut.i_dmi_req_valid.value = 0


def _answer(dut: Any) -> tuple[int, int] | None:
    """Return the (status, data) answered in this cycle, or None."""
    if not int(dut.o_dmi_resp_valid.value):
        return None
    return int(dut.o_dmi_resp_op.value), int(dut.o_dmi_resp_data.value)


async def _request(dut: Any, op: int, addr: int, data: int = 0) -> tuple[int, int]:
    """One request out of reset: answered the next cycle, once."""
    await _present(dut, op, addr, data)
    answer = _answer(dut)
    assert answer is not None, "no answer the cycle after the request"
    await FallingEdge(dut.i_clk)
    assert _answer(dut) is None, "one request was answered twice"
    return answer


@cocotb.test()
async def test_request_in_reset_waits_for_the_reset_to_end(dut: Any) -> None:
    """A request made in reset is answered and handled once, after the reset ends.

    The write sets dmactive, the one register a write reaches while the
    module is inactive, so its effect shows that the request was handled.
    """
    await _setup(dut)
    await _present(dut, OP_WRITE, DM_DMCONTROL, 1)
    for _ in range(20):
        assert _answer(dut) is None, "answered while the module was in reset"
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    answers = []
    for _ in range(5):
        await FallingEdge(dut.i_clk)
        answer = _answer(dut)
        if answer is not None:
            answers.append(answer)
    assert answers == [(STATUS_OK, 0)], f"answers after the reset: {answers}"
    status, dmcontrol = await _request(dut, OP_READ, DM_DMCONTROL)
    assert status == STATUS_OK and dmcontrol & 1 == 1, (
        f"the write made in reset was not handled: dmcontrol {dmcontrol:#x}"
    )


@cocotb.test()
async def test_cancel_pending_dmi_write(dut: Any) -> None:
    """An abandoned write cannot take effect when system reset ends."""
    await _setup(dut)
    await _present(dut, OP_WRITE, DM_DMCONTROL, 1)
    dut.i_dmi_cancel.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_dmi_cancel.value = 0
    dut.i_rst.value = 0
    for _ in range(4):
        await FallingEdge(dut.i_clk)
        assert _answer(dut) is None
    assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 0)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0)
    assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 1)


@cocotb.test()
async def test_answers_every_request_the_next_cycle(dut: Any) -> None:
    """Out of reset, reads and writes are answered the next cycle with their data."""
    await _setup(dut)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0)
    status, dmstatus = await _request(dut, OP_READ, DM_DMSTATUS)
    assert status == STATUS_OK and dmstatus & 0xF == 2, f"dmstatus {dmstatus:#x}"
    assert await _request(dut, OP_WRITE, DM_DATA0, 0xCAFE_F00D) == (STATUS_OK, 0)
    assert await _request(dut, OP_READ, DM_DATA0) == (STATUS_OK, 0xCAFE_F00D)


DM_COMMAND = 0x17
DEBUG_ABSTRACT_ADDR = 0x17C08
DEBUG_RESUME_ADDR = 0x17C38
COMMAND_POSTEXEC = 1 << 18


async def _go_edge(dut: Any, **inputs: int) -> tuple[int, int]:
    await FallingEdge(dut.i_clk)
    for name, value in inputs.items():
        getattr(dut, name).value = value
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    return int(dut.o_go.value), int(dut.o_go_addr.value)


async def _drain_slice(dut: Any) -> None:
    for _ in range(40):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_go.value), "GO preceded slice publication"
        if not int(dut.o_slice_req_valid.value):
            return
    raise AssertionError("slice words did not drain")


async def _activate_hart(dut: Any) -> None:
    await _go_edge(
        dut,
        i_rst=0,
        i_debug_mode=1,
        i_parked=1,
        i_go_taken=0,
        i_slice_req_ready=1,
        i_slice_all_done=0,
    )
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0)
    await _drain_slice(dut)


async def _prepare_go(
    dut: Any, *, resume: bool, publish: bool = True, command: int = 0
) -> int:
    await _go_edge(dut, i_slice_all_done=0)
    if resume:
        assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 30) | 1) == (
            STATUS_OK,
            1,
        )
        target = DEBUG_RESUME_ADDR
    else:
        assert await _request(dut, OP_WRITE, DM_COMMAND, command) == (STATUS_OK, 0)
        target = DEBUG_ABSTRACT_ADDR
    await _drain_slice(dut)
    for _ in range(3):
        assert (await _go_edge(dut))[0] == 0
    if publish:
        assert (await _go_edge(dut, i_slice_all_done=1))[0] == 0
    return target


async def _complete_go(dut: Any, *, resume: bool) -> None:
    assert (await _go_edge(dut, i_go_taken=1))[0] == 0
    if resume:
        await _go_edge(dut, i_go_taken=0, i_debug_mode=0)
        await _go_edge(dut, i_debug_mode=1, i_parked=1)
    else:
        await _go_edge(dut, i_go_taken=0, i_parked=0)
        await _go_edge(dut, i_parked=1)
    for _ in range(6):
        assert (await _go_edge(dut))[0] == 0, "acknowledged GO replayed"


@cocotb.test()
async def test_registered_go_target_and_acknowledgement(dut: Any) -> None:
    """Command and resume targets align with GO and stay stable until acceptance."""
    await _setup(dut)
    await _activate_hart(dut)
    for resume in (False, True, False):
        target = await _prepare_go(dut, resume=resume)
        assert await _go_edge(dut) == (1, target)
        for _ in range(8):
            assert await _go_edge(dut) == (1, target)
        await _complete_go(dut, resume=resume)


@cocotb.test()
async def test_module_reset_clears_pending_and_presented_go(dut: Any) -> None:
    """Reset cancels requests before release and while they wait for acceptance."""
    await _setup(dut)
    for resume in (False, True):
        for released in (False, True):
            await _activate_hart(dut)
            target = await _prepare_go(dut, resume=resume)
            if released:
                assert await _go_edge(dut) == (1, target)
            assert (await _go_edge(dut, i_rst=1))[0] == 0
            for _ in range(3):
                assert (await _go_edge(dut))[0] == 0
    await _activate_hart(dut)
    target = await _prepare_go(dut, resume=False)
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=False)


@cocotb.test()
async def test_reset_before_publication(dut: Any) -> None:
    """Reactivate with a new program buffer while completion is still low."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=False, publish=False)
    assert (await _go_edge(dut, i_rst=1))[0] == 0
    await _activate_hart(dut)
    await _go_edge(dut, i_slice_req_ready=0)
    words = [((40 + i) << 20) | 0x293 for i in range(8)]  # addi t0,zero,imm
    for index, word in enumerate(words):
        assert await _request(dut, OP_WRITE, 0x20 + index, word) == (STATUS_OK, 0)
    assert await _request(dut, OP_WRITE, DM_COMMAND, 1 << 18) == (STATUS_OK, 0)
    dut.i_slice_req_ready.value = 1
    for index in range(3 + len(words)):
        assert not dut.o_go.value and dut.o_slice_req_valid.value
        assert int(dut.o_slice_word_addr.value) == (DEBUG_ABSTRACT_ADDR >> 2) + index
        if index >= 3:
            assert int(dut.o_slice_data.value) == words[index - 3]
        await FallingEdge(dut.i_clk)
    assert not dut.o_slice_req_valid.value
    for _ in range(16):
        assert (await _go_edge(dut))[0] == 0
    assert (await _go_edge(dut, i_slice_all_done=1))[0] == 0
    assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
    await _complete_go(dut, resume=False)


@cocotb.test()
async def test_deactivation_cancels_go_and_allows_a_fresh_request(dut: Any) -> None:
    """Clearing dmactive resets the request with the command/resume sequencer."""
    await _setup(dut)
    for resume in (False, True):
        for released in (False, True):
            await _activate_hart(dut)
            target = await _prepare_go(dut, resume=resume, publish=released)
            if released:
                assert await _go_edge(dut) == (1, target)
                assert await _request(dut, OP_WRITE, DM_DMCONTROL, 0) == (STATUS_OK, 1)
            else:
                assert (
                    await _go_edge(
                        dut,
                        i_slice_all_done=1,
                        i_dmi_req_valid=1,
                        i_dmi_req_op=OP_WRITE,
                        i_dmi_req_addr=DM_DMCONTROL,
                        i_dmi_req_data=0,
                    )
                )[0] == 0
                assert _answer(dut) == (STATUS_OK, 1)
                assert (await _go_edge(dut, i_dmi_req_valid=0))[0] == 0
            for _ in range(5):
                assert (await _go_edge(dut))[0] == 0
    await _activate_hart(dut)
    target = await _prepare_go(dut, resume=True)
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=True)


@cocotb.test()
async def test_dirty_words_wait_and_preserve_overlapping_write(dut: Any) -> None:
    """Writer stalls hold the selected word, and a concurrent DMI write wins."""
    await _setup(dut)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    dut.i_slice_req_ready.value = 0
    await FallingEdge(dut.i_clk)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0)
    assert int(dut.o_slice_req_valid.value)
    base_word = 0x17C00 >> 2
    assert int(dut.o_slice_word_addr.value) == base_word
    assert int(dut.o_slice_data.value) == 0x0000_006F
    for _ in range(3):
        await FallingEdge(dut.i_clk)
        assert int(dut.o_slice_req_valid.value)
        assert int(dut.o_slice_word_addr.value) == base_word
        assert int(dut.o_slice_data.value) == 0x0000_006F

    assert await _request(dut, OP_WRITE, 0x20, 0x1122_3344) == (STATUS_OK, 0)
    dut.i_slice_req_ready.value = 1
    for index in range(5):
        assert int(dut.o_slice_req_valid.value)
        assert int(dut.o_slice_word_addr.value) == base_word + index
        await FallingEdge(dut.i_clk)
    dut.i_slice_req_ready.value = 0
    assert int(dut.o_slice_word_addr.value) == base_word + 5
    assert int(dut.o_slice_data.value) == 0x1122_3344
    await FallingEdge(dut.i_clk)
    dut.i_dmi_req_valid.value = 1
    dut.i_dmi_req_op.value = OP_WRITE
    dut.i_dmi_req_addr.value = 0x20
    dut.i_dmi_req_data.value = 0x5566_7788
    dut.i_slice_req_ready.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_dmi_req_valid.value = 0
    dut.i_slice_req_ready.value = 0
    answer = _answer(dut)
    assert answer is not None and answer[0] == STATUS_OK
    assert int(dut.o_slice_req_valid.value)
    assert int(dut.o_slice_word_addr.value) == base_word + 5
    assert int(dut.o_slice_data.value) == 0x5566_7788
    await FallingEdge(dut.i_clk)
    dut.i_slice_req_ready.value = 1
    for index in range(5, 16):
        assert int(dut.o_slice_req_valid.value)
        assert int(dut.o_slice_word_addr.value) == base_word + index
        await FallingEdge(dut.i_clk)
    dut.i_slice_req_ready.value = 0
    assert not int(dut.o_slice_req_valid.value)

    assert await _request(dut, OP_WRITE, 0x28, 0xAABB_CCDD) == (STATUS_OK, 0)
    assert not int(dut.o_slice_req_valid.value)
    assert await _request(dut, OP_WRITE, 0x27, 0x99AA_BBCC) == (STATUS_OK, 0)
    assert int(dut.o_slice_req_valid.value)
    assert int(dut.o_slice_word_addr.value) == base_word + 12
    assert int(dut.o_slice_data.value) == 0x99AA_BBCC
    dut.i_slice_req_ready.value = 1
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_slice_req_valid.value)


DM_ABSTRACTCS = 0x16
DM_HALTSUM0 = 0x40
DMSTATUS_HALTED = 0b11 << 8
DMSTATUS_RUNNING = 0b11 << 10
DMSTATUS_UNAVAIL = 0b11 << 12
ABSTRACTCS_BUSY = 1 << 12
CMDERR_HALT_RESUME = 4


async def _dmstatus(dut: Any) -> int:
    status, value = await _request(dut, OP_READ, DM_DMSTATUS)
    assert status == STATUS_OK
    return value


async def _abstractcs(dut: Any) -> tuple[int, int]:
    """Return (busy, cmderr)."""
    status, value = await _request(dut, OP_READ, DM_ABSTRACTCS)
    assert status == STATUS_OK
    return (value >> 12) & 1, (value >> 8) & 7


async def _clear_cmderr(dut: Any) -> None:
    assert (await _request(dut, OP_WRITE, DM_ABSTRACTCS, 0x700))[0] == STATUS_OK


@cocotb.test()
async def test_fatal_stop_reports_unavailable(dut: Any) -> None:
    """A fatal stop reads as unavailable, also for a hart already in Debug Mode."""
    await _setup(dut)
    await _activate_hart(dut)
    status = await _dmstatus(dut)
    assert status & DMSTATUS_HALTED == DMSTATUS_HALTED, f"dmstatus {status:#x}"
    assert not status & (DMSTATUS_RUNNING | DMSTATUS_UNAVAIL)
    assert (await _request(dut, OP_READ, DM_HALTSUM0))[1] == 1
    await _go_edge(dut, i_hart_fatal_stop=1)
    status = await _dmstatus(dut)
    assert status & DMSTATUS_UNAVAIL == DMSTATUS_UNAVAIL, f"dmstatus {status:#x}"
    assert not status & (DMSTATUS_HALTED | DMSTATUS_RUNNING), f"dmstatus {status:#x}"
    assert (await _request(dut, OP_READ, DM_HALTSUM0))[1] == 0
    await _go_edge(dut, i_hart_fatal_stop=0)
    status = await _dmstatus(dut)
    assert status & DMSTATUS_HALTED == DMSTATUS_HALTED and not status & DMSTATUS_UNAVAIL


@cocotb.test()
async def test_fatal_stop_refuses_a_command(dut: Any) -> None:
    """A supported command on an unavailable hart reports cmderr 4."""
    await _setup(dut)
    await _activate_hart(dut)
    await _go_edge(dut, i_hart_fatal_stop=1, i_slice_all_done=1)
    assert await _request(dut, OP_WRITE, DM_COMMAND, 0) == (STATUS_OK, 0)
    for _ in range(10):
        assert (await _go_edge(dut))[0] == 0, "a refused command requested a GO"
    assert await _abstractcs(dut) == (0, CMDERR_HALT_RESUME)
    await _clear_cmderr(dut)
    assert await _abstractcs(dut) == (0, 0)


@cocotb.test()
async def test_fatal_stop_ends_a_command_in_flight(dut: Any) -> None:
    """A command in flight ends with cmderr 4 and busy clears, in every state."""
    await _setup(dut)
    for state in ("go", "start", "done"):
        await _go_edge(dut, i_rst=1, i_hart_fatal_stop=0, i_go_taken=0, i_parked=1)
        await _activate_hart(dut)
        await _prepare_go(dut, resume=False)
        assert (await _go_edge(dut))[0] == 1
        assert (await _abstractcs(dut))[0] == 1
        if state != "go":
            await _go_edge(dut, i_go_taken=1)
            await _go_edge(dut, i_go_taken=0)
        if state == "done":
            await _go_edge(dut, i_parked=0)
        await _go_edge(dut, i_hart_fatal_stop=1)
        for _ in range(3):
            assert (await _go_edge(dut))[0] == 0, f"GO after the stop ({state})"
        assert await _abstractcs(dut) == (0, CMDERR_HALT_RESUME), state
        await _clear_cmderr(dut)


@cocotb.test()
async def test_fatal_stop_ignores_resume_and_keeps_the_halt_level(dut: Any) -> None:
    """Resumereq starts nothing and a resume in flight ends; haltreq stays a level."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=True)
    assert (await _go_edge(dut))[0] == 1
    await _go_edge(dut, i_hart_fatal_stop=1)
    for _ in range(3):
        assert (await _go_edge(dut))[0] == 0, "resume GO after the stop"
    assert not (await _dmstatus(dut)) & (1 << 17), "resumeack after an ended resume"
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 30) | 1) == (STATUS_OK, 1)
    for _ in range(10):
        assert (await _go_edge(dut))[0] == 0, "resumereq started a resume"
    assert not (await _dmstatus(dut)) & (1 << 17)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 31) | 1) == (STATUS_OK, 1)
    assert int(dut.o_haltreq.value) == 1, "haltreq is a level the module keeps"
    assert (await _dmstatus(dut)) & DMSTATUS_UNAVAIL == DMSTATUS_UNAVAIL


@cocotb.test()
async def test_fatal_stop_resumereq_clears_a_stale_acknowledge(dut: Any) -> None:
    """A resumereq after the stop clears the old acknowledge and starts nothing."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=True)
    assert (await _go_edge(dut))[0] == 1
    await _complete_go(dut, resume=True)
    assert (await _dmstatus(dut)) & (1 << 17), (
        "the completed resume was not acknowledged"
    )
    await _go_edge(dut, i_hart_fatal_stop=1)
    assert (await _dmstatus(dut)) & (1 << 17), (
        "the stop alone must not clear the acknowledge"
    )
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 30) | 1) == (STATUS_OK, 1)
    for _ in range(10):
        assert (await _go_edge(dut))[0] == 0, "resumereq started a resume"
    status = await _dmstatus(dut)
    assert not status & (0b11 << 16), f"stale resumeack survived the write: {status:#x}"
    assert status & DMSTATUS_UNAVAIL == DMSTATUS_UNAVAIL


@cocotb.test()
async def test_halt_preserves_resume_ack(dut: Any) -> None:
    """A simultaneous halt and resume leaves a previous acknowledgement set."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=True)
    assert (await _go_edge(dut))[0] == 1
    await _complete_go(dut, resume=True)
    assert (await _dmstatus(dut)) & (1 << 17)
    await _request(dut, OP_WRITE, DM_DMCONTROL, 0xC000_0001)
    assert int(dut.o_haltreq.value)
    for _ in range(5):
        assert (await _go_edge(dut))[0] == 0
    assert (await _dmstatus(dut)) & (1 << 17)


@cocotb.test()
async def test_running_hart_discards_resume(dut: Any) -> None:
    """An ignored request still clears the last acknowledgement."""
    await _setup(dut)
    await _activate_hart(dut)
    target = await _prepare_go(dut, resume=True)
    assert await _go_edge(dut) == (1, target)
    await _go_edge(dut, i_go_taken=1)
    await _go_edge(dut, i_go_taken=0, i_debug_mode=0, i_parked=0)
    ack = 0b11 << 16
    mask = DMSTATUS_RUNNING | DMSTATUS_HALTED | DMSTATUS_UNAVAIL | ack
    assert (await _dmstatus(dut)) & mask == DMSTATUS_RUNNING | ack

    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 30) | 1) == (STATUS_OK, 1)
    for _ in range(4):
        assert (await _go_edge(dut))[0] == 0
    assert (await _dmstatus(dut)) & mask == DMSTATUS_RUNNING

    # Halting later must not release a stale request. A new one can resume.
    await _go_edge(dut, i_debug_mode=1, i_parked=1)
    for _ in range(5):
        assert (await _go_edge(dut))[0] == 0
    assert (await _dmstatus(dut)) & mask == DMSTATUS_HALTED
    await _prepare_go(dut, resume=True)
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=True)
    assert (await _dmstatus(dut)) & mask == DMSTATUS_HALTED | ack


@cocotb.test()
async def test_narrow_transfer_then_program_buffer_write(dut: Any) -> None:
    """Only the transfer's first ddata write preserves the high word."""
    await _setup(dut)
    await _activate_hart(dut)
    await _request(dut, OP_WRITE, DM_DATA0 + 1, 0x1122_3344)
    # Access Register, aarsize=2, postexec and transfer, read x5.
    await _request(dut, OP_WRITE, DM_COMMAND, 0x0026_1005)
    await _drain_slice(dut)
    await _go_edge(dut, i_slice_all_done=1)
    assert (await _go_edge(dut))[0] == 1
    await _go_edge(dut, i_go_taken=1)
    await _go_edge(dut, i_go_taken=0, i_parked=0)
    await _go_edge(dut, i_data_we=1, i_data_wdata=0xFFFF_FFFF_5566_7788)
    assert int(dut.o_data.value) == 0x1122_3344_5566_7788
    await _go_edge(dut, i_data_wdata=0xABCD_EF01_2345_6789)
    assert int(dut.o_data.value) == 0xABCD_EF01_2345_6789
    await _go_edge(dut, i_data_we=0, i_parked=1)
    # CmdCheck still monitors the park cycle for a mirror overflow.
    assert await _abstractcs(dut) == (1, 0)
    assert await _abstractcs(dut) == (0, 0)


@cocotb.test()
async def test_busy_error_survives_clear_until_idle(dut: Any) -> None:
    """A busy W1C access preserves an earlier collision and the executing command."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=False)
    assert (await _go_edge(dut))[0] == 1
    assert await _request(dut, OP_READ, DM_COMMAND) == (STATUS_OK, 0)
    assert await _abstractcs(dut) == (1, 0)
    await _request(dut, OP_READ, 0x27)
    await _clear_cmderr(dut)
    await _complete_go(dut, resume=False)
    assert await _abstractcs(dut) == (0, 1)
    await _clear_cmderr(dut)
    assert await _abstractcs(dut) == (0, 0)


@cocotb.test()
@cocotb.parametrize(halted=(False, True), transfer=(False, True))
async def test_access_register_reserved_bit(
    dut: Any, halted: bool, transfer: bool
) -> None:
    """A nonzero Access Register bit 23 must fail before transfer or postexec."""
    await _setup(dut)
    await _activate_hart(dut)
    await _go_edge(dut, i_debug_mode=int(halted), i_parked=int(halted))
    # Execute the program buffer with or without a preceding write to x5.
    command = 0x0037_1005 if transfer else COMMAND_POSTEXEC
    dut.i_slice_req_ready.value = 0
    await _request(dut, OP_WRITE, DM_COMMAND, command | (1 << 23))
    assert await _abstractcs(dut) == (0, 2)
    assert not dut.o_slice_req_valid.value and not dut.o_go.value
    # A supported request cannot get past the sticky error.
    await _request(dut, OP_WRITE, DM_COMMAND, command)
    assert await _abstractcs(dut) == (0, 2)
    await _clear_cmderr(dut)
    dut.i_slice_req_ready.value = 1
    if halted:
        await _prepare_go(dut, resume=False, command=command)
        assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
        await _complete_go(dut, resume=False)
        assert await _abstractcs(dut) == (0, 0)
    else:
        await _request(dut, OP_WRITE, DM_COMMAND, command)
        assert await _abstractcs(dut) == (0, CMDERR_HALT_RESUME)


@cocotb.test()
@cocotb.parametrize(
    result=("exception", "overflow", "stop"),
    collision=("none", "executing", "completion"),
)
async def test_busy_error_at_completion(dut: Any, result: str, collision: str) -> None:
    """A second command during busy takes precedence over the first command's error."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=False, command=COMMAND_POSTEXEC)
    assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
    await _go_edge(dut, i_go_taken=1)
    await _go_edge(dut, i_go_taken=0, i_parked=0)
    second = 0x0032_1005  # Read x5 at XLEN.
    if collision == "executing":
        await _request(dut, OP_WRITE, DM_COMMAND, second)
    assert (await _abstractcs(dut))[0] == 1
    if result == "stop":
        # _abstractcs returns on a falling edge. Advance past the next
        # rising edge so _request drives valid before the stop is sampled.
        await _go_edge(dut)
        dut.i_hart_fatal_stop.value = 1
    else:
        # The final busy cycle checks the re-park result and mirror overflow.
        await _go_edge(
            dut,
            i_parked=1,
            i_cmd_err=int(result == "exception"),
            i_slice_overflow=int(result == "overflow"),
        )
    if collision == "completion":
        await _request(dut, OP_WRITE, DM_COMMAND, second)
    else:
        await _go_edge(dut)
    status = {"exception": 3, "overflow": 7, "stop": CMDERR_HALT_RESUME}
    assert await _abstractcs(dut) == (0, status[result] if collision == "none" else 1)
    assert not dut.o_go.value and not dut.o_slice_req_valid.value
    await _clear_cmderr(dut)
    assert await _abstractcs(dut) == (0, 0)


DM_ABSTRACTAUTO = 0x18
DM_PROGBUF0 = 0x20


@cocotb.test()
async def test_acknowledge_hart_reset(dut: Any) -> None:
    """Both havereset bits persist until acknowledged and track a new reset."""
    await _setup(dut)
    await _activate_hart(dut)
    mask = 3 << 18  # anyhavereset and allhavereset of the single hart

    async def check(expected: int) -> None:
        status, value = await _request(dut, OP_READ, DM_DMSTATUS)
        assert status == STATUS_OK and value & mask == expected, hex(value)

    await check(0)
    for held in (False, True):
        await _go_edge(dut, i_core_in_reset=1, i_debug_mode=0, i_parked=0)
        await _go_edge(dut, i_core_in_reset=int(held))
        await check(mask)
        await _request(dut, OP_WRITE, DM_DMCONTROL, 1)
        await check(mask)
        await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 28) | 1)
        if held:
            # A continuing reset sets the sticky status again.
            await _go_edge(dut, i_core_in_reset=0)
            await check(mask)
            await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 28) | 1)
        await check(0)


@cocotb.test()
async def test_single_hart_dmi_map(dut: Any) -> None:
    """Check the active module's whole DMI map, including unimplemented addresses."""
    await _setup(dut)
    await _activate_hart(dut)

    # One parked hart and two scratch registers. The implicit EBREAK is
    # outside the buffer, and abstractcs reports the data window size.
    preset = {
        DM_DMCONTROL: 1,
        DM_DMSTATUS: 0x0040_0382,
        0x12: 0x0020_17B4,  # hartinfo
        DM_ABSTRACTCS: 0x0800_0000 | DM_DATA_COUNT,
        DM_HALTSUM0: 1,
    }
    words = (
        *range(DM_DATA0, DM_DATA0 + DM_DATA_COUNT),
        *range(DM_PROGBUF0, DM_PROGBUF0 + 8),
    )
    implemented = set(preset) | set(words) | {DM_COMMAND, DM_ABSTRACTAUTO}

    async def check_map(contents: dict[int, int]) -> None:
        for addr in range(128):
            expected = contents.get(addr, 0)
            reply = await _request(dut, OP_READ, addr)
            assert reply == (STATUS_OK, expected), (
                f"DMI {addr:#x}: {reply}, want {expected:#x}"
            )

    await check_map(preset)
    values = {addr: 0xA5C0_FF00 | addr for addr in words}
    for addr, value in values.items():
        await _request(dut, OP_WRITE, addr, value)

    # Probe HARTSELLEN and hasel, then the optional hartreset bit.
    for control in (0x07FF_FFC1, 0x2000_0001):
        await _request(dut, OP_WRITE, DM_DMCONTROL, control)
        assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 1)
        assert not dut.o_ndmreset.value and not dut.o_haltreq.value
    for addr in range(128):
        if addr not in implemented:
            await _request(dut, OP_WRITE, addr, 0xFFFF_FFFF)
    await check_map(preset | values)

    # Verify that reactivation exposes reset data and program words.
    await _request(dut, OP_WRITE, DM_DMCONTROL, 0)
    await _request(dut, OP_WRITE, DM_DMCONTROL, 1)
    await check_map(preset)


@cocotb.test()
@cocotb.parametrize(halted=(False, True))
async def test_unsupported_command_types(dut: Any, halted: bool) -> None:
    """Only type 0 is supported. State cannot turn another type into a valid command."""
    await _setup(dut)
    await _activate_hart(dut)
    await _go_edge(dut, i_debug_mode=int(halted), i_parked=int(halted))
    dut.i_slice_req_ready.value = 0
    for kind in range(1, 256):
        # Type 1 is Quick Access, 2 is Access Memory. No custom command
        # exists. Zero control bits would be a supported type 0 command.
        await _request(dut, OP_WRITE, DM_COMMAND, kind << 24)
        assert await _abstractcs(dut) == (0, 2), hex(kind)
        assert not dut.o_slice_req_valid.value and not dut.o_go.value
        if kind in (1, 2):
            # Clearing bits 10 and 8 cannot clear bit 9 (W1C).
            await _request(dut, OP_WRITE, DM_ABSTRACTCS, 0x500)
            assert await _abstractcs(dut) == (0, 2)
        await _request(dut, OP_WRITE, DM_ABSTRACTCS, 0x200)
        assert await _abstractcs(dut) == (0, 0), hex(kind)


@cocotb.test()
async def test_abstractauto_enables(dut: Any) -> None:
    """Only the two data and eight program words have autoexec enables."""
    await _setup(dut)
    await _activate_hart(dut)
    mask = 0x00FF_0003
    assert await _request(dut, OP_READ, DM_ABSTRACTAUTO) == (STATUS_OK, 0)
    await _request(dut, OP_WRITE, DM_ABSTRACTAUTO, 0xFFFF_FFFF)
    assert await _request(dut, OP_READ, DM_ABSTRACTAUTO) == (STATUS_OK, mask)
    await _prepare_go(dut, resume=False, command=COMMAND_POSTEXEC)
    assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
    await _request(dut, OP_WRITE, DM_ABSTRACTAUTO, 0)
    await _complete_go(dut, resume=False)
    assert await _abstractcs(dut) == (0, 1)
    assert await _request(dut, OP_READ, DM_ABSTRACTAUTO) == (STATUS_OK, mask)
    await _request(dut, OP_WRITE, DM_DMCONTROL, 0)
    await _request(dut, OP_WRITE, DM_DMCONTROL, 1)
    assert await _request(dut, OP_READ, DM_ABSTRACTAUTO) == (STATUS_OK, 0)


@cocotb.test()
@cocotb.parametrize(op=(OP_READ, OP_WRITE))
async def test_autoexec_after_busy_error(dut: Any, op: int) -> None:
    """Busy word accesses fail and an ignored command cannot replace a retry."""
    await _setup(dut)
    await _activate_hart(dut)
    # Debug 0.13.2 §§3.12.6–8, 3.12.11–12. Hold GO so the hart cannot
    # change data or program words during a colliding DMI operation.
    words = [(DM_DATA0, 0), (DM_DATA0 + 1, 1)]
    words.extend((DM_PROGBUF0 + i, 16 + i) for i in range(8))
    contents = {addr: 0x1234_0500 + addr for addr, _ in words}
    for addr, value in contents.items():
        status, _ = await _request(dut, OP_WRITE, addr, value)
        assert status == STATUS_OK
    data_pair = (contents[DM_DATA0 + 1] << 32) | contents[DM_DATA0]
    for addr, bit in words:
        tag = f"DMI op={op} addr={addr:#x}"
        await _request(dut, OP_WRITE, DM_ABSTRACTAUTO, 1 << bit)
        await _prepare_go(dut, resume=False, command=COMMAND_POSTEXEC)
        assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
        await _request(dut, op, addr, 0xA5A5_5A5A)
        assert int(dut.o_data.value) == data_pair, tag
        assert not dut.o_slice_req_valid.value, tag
        await _complete_go(dut, resume=False)
        assert await _abstractcs(dut) == (0, 1), tag

        # Neither an explicit read of x5 nor autoexec can start with the
        # error latched. After W1C only the original postexec may run.
        await _go_edge(dut, i_slice_req_ready=0, i_slice_all_done=0)
        await _request(dut, OP_WRITE, DM_COMMAND, 0x0032_1005)
        assert await _request(dut, OP_READ, addr) == (STATUS_OK, contents[addr]), tag
        assert await _abstractcs(dut) == (0, 1), tag
        assert not dut.o_slice_req_valid.value and not dut.o_go.value, tag
        await _clear_cmderr(dut)
        await _request(dut, OP_READ, addr)
        assert (await _abstractcs(dut))[0] == 1, tag
        dut.i_slice_req_ready.value = 1
        for offset in range(3):
            assert dut.o_slice_req_valid.value and not dut.o_go.value, tag
            word = (DEBUG_ABSTRACT_ADDR >> 2) + offset
            assert int(dut.o_slice_word_addr.value) == word, tag
            assert int(dut.o_slice_data.value) == INSN_NOP, (tag, offset)
            await FallingEdge(dut.i_clk)
        assert not dut.o_slice_req_valid.value, tag
        await _go_edge(dut, i_slice_all_done=1)
        assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
        await _complete_go(dut, resume=False)
        assert await _abstractcs(dut) == (0, 0), tag


@cocotb.test()
@cocotb.parametrize(index=range(8))
async def test_program_buffer_autoexec(dut: Any, index: int) -> None:
    """A DMI access reruns the command after the selected word is visible."""
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=False, command=COMMAND_POSTEXEC)
    assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
    await _complete_go(dut, resume=False)
    addr = DM_PROGBUF0 + index
    word = 0x0010_0293 | (index << 21)  # addi x5, zero, 2*index+1
    await _request(dut, OP_WRITE, DM_ABSTRACTAUTO, 1 << (16 + index))
    await _request(dut, OP_READ, addr ^ 1)
    assert await _abstractcs(dut) == (0, 0)
    for op in (OP_WRITE, OP_READ):
        await _go_edge(dut, i_slice_all_done=0, i_slice_req_ready=0)
        status, data = await _request(dut, op, addr, word)
        assert status == STATUS_OK
        if op == OP_READ:
            assert data == word
        assert await _abstractcs(dut) == (1, 0)
        # Three synthesized words precede the program buffer. A write
        # must publish its new instruction in the same pass as the command.
        dut.i_slice_req_ready.value = 1
        for offset in range(3 + int(op == OP_WRITE)):
            assert not dut.o_go.value and dut.o_slice_req_valid.value
            if offset == 3:
                assert (
                    int(dut.o_slice_word_addr.value)
                    == (DEBUG_ABSTRACT_ADDR >> 2) + 3 + index
                )
                assert int(dut.o_slice_data.value) == word
            await FallingEdge(dut.i_clk)
        assert not dut.o_slice_req_valid.value
        assert (await _go_edge(dut, i_slice_all_done=1))[0] == 0
        assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
        await _complete_go(dut, resume=False)
        assert await _abstractcs(dut) == (0, 0)


@cocotb.test()
async def test_program_buffer_byte_lanes(dut: Any) -> None:
    """Only selected program-buffer bytes change and no mirror is reissued."""
    await _setup(dut)
    await _activate_hart(dut)
    for index in range(8):
        await _request(dut, OP_WRITE, 0x20 + index, 0xFFFF_FFFF)
    await _drain_slice(dut)
    expected = bytearray([0xFF] * 32)
    base = 0x17C14
    for offset, mask in ((-4, 0xFF), (4, 0xFF), (12, 0x59), (20, 0x82), (28, 0xFF)):
        data = bytes(range(4 + offset, 12 + offset))
        await _go_edge(
            dut,
            i_store_valid=1,
            i_store_addr=(base + offset) >> 3,
            i_store_data=int.from_bytes(data, "little"),
            i_store_strb=mask,
        )
        for lane, byte in enumerate(data):
            if mask & (1 << lane) and 0 <= offset + lane < len(expected):
                expected[offset + lane] = byte
        assert not int(dut.o_slice_req_valid.value)
    await _go_edge(dut, i_store_valid=0)
    for index in range(8):
        word = int.from_bytes(expected[4 * index : 4 * index + 4], "little")
        assert await _request(dut, OP_READ, 0x20 + index) == (STATUS_OK, word)


RESUME_STAGES = ("sync", "staged", "stalled", "taken")


async def _start_resume(dut: Any, stage: str) -> None:
    """Drive a resume to ``stage``.

    "sync" waits for the slice, "staged" has GO due, "stalled" has GO up and
    untaken for several clocks, and "taken" has GO accepted.
    """
    target = await _prepare_go(dut, resume=True, publish=stage != "sync")
    if stage in ("stalled", "taken"):
        for _ in range(3):
            assert await _go_edge(dut) == (1, target)
    if stage == "taken":
        assert (await _go_edge(dut, i_go_taken=1))[0] == 0
    state = {"sync": 1, "staged": 2, "stalled": 2, "taken": 3}[stage]
    assert int(dut.res_state_q.value) == state and not int(dut.resumeack_q.value)


@cocotb.test()
@cocotb.parametrize(cause=("reset", "fatal", "deactivate"), stage=RESUME_STAGES)
async def test_resume_interrupted_before_dret(dut: Any, cause: str, stage: str) -> None:
    """Lose Debug Mode on the same edge as reset, a fatal stop or deactivation.

    No dret ran, so the interrupted resume is never acknowledged, wherever it is.
    """
    await _setup(dut)
    await _activate_hart(dut)
    await _start_resume(dut, stage)
    interruption = {
        "reset": {"i_core_in_reset": 1},
        "fatal": {"i_hart_fatal_stop": 1},
        "deactivate": {
            "i_dmi_req_valid": 1,
            "i_dmi_req_op": OP_WRITE,
            "i_dmi_req_addr": DM_DMCONTROL,
            "i_dmi_req_data": 0,
        },
    }[cause]
    go, _ = await _go_edge(
        dut, i_go_taken=0, i_parked=0, i_debug_mode=0, **interruption
    )
    ack = int(dut.resumeack_q.value)
    assert go == 0 and int(dut.res_state_q.value) == 0
    if cause == "deactivate":
        assert not int(dut.dmactive_q.value)
        dut.i_dmi_req_valid.value = 0
    else:
        assert int(dut.unavail.value)
    await _go_edge(dut, i_core_in_reset=0)
    status = await _dmstatus(dut)
    cocotb.log.info("cause=%s stage=%s ack=%d dmstatus=%#x", cause, stage, ack, status)
    assert not ack and not status & (3 << 16), (
        f"aborted resume acknowledged {status:#x}"
    )


@cocotb.test()
@cocotb.parametrize(stage=("sync", "staged", "presented", "stalled"))
async def test_program_dret_ends_a_pending_resume(dut: Any, stage: str) -> None:
    """A program that outlived a deactivation returns by its own dret during a resume.

    The resume ends there and is acknowledged. No GO stays pending, so a later
    halt is not resumed. A GO presented before the dret reads 1 on the first clock
    outside Debug Mode and is withdrawn on the edge that ends the resume.
    """
    await _setup(dut)
    await _activate_hart(dut)
    # A postexec command: its GO is taken and the program never parks again.
    await _prepare_go(dut, resume=False, command=COMMAND_POSTEXEC)
    assert (await _go_edge(dut))[0] == 1
    await _go_edge(dut, i_go_taken=1)
    await _go_edge(dut, i_go_taken=0, i_parked=0)
    # Deactivation drops the command but not the program.
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 0) == (STATUS_OK, 1)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0)
    await _drain_slice(dut)
    assert int(dut.i_debug_mode.value) and not int(dut.i_parked.value)

    target = await _prepare_go(dut, resume=True, publish=stage != "sync")
    if stage in ("presented", "stalled"):
        for _ in range(1 if stage == "presented" else 5):
            assert await _go_edge(dut) == (1, target)
    assert int(dut.res_state_q.value) == (1 if stage == "sync" else 2)

    # The program's own dret: the hart leaves Debug Mode without taking GO.
    await FallingEdge(dut.i_clk)
    dut.i_debug_mode.value = 0
    await Timer(1, unit="ns")
    assert int(dut.o_go.value) == int(stage in ("presented", "stalled"))
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ns")
    assert int(dut.res_state_q.value) == 0, "the resume stayed pending"
    assert not int(dut.o_go.value), "GO stayed up outside Debug Mode"
    assert int(dut.resumeack_q.value), "the dret did not acknowledge the resume"
    await _go_edge(dut, i_slice_all_done=1)
    for _ in range(8):
        assert (await _go_edge(dut))[0] == 0, "GO outside Debug Mode"
    status = await _dmstatus(dut)
    assert status & (0b11 << 16) == 0b11 << 16, hex(status)
    assert status & DMSTATUS_RUNNING == DMSTATUS_RUNNING, hex(status)

    # A later halt must not be resumed by what is left of that request.
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 31) | 1) == (STATUS_OK, 1)
    assert int(dut.o_haltreq.value)
    for _ in range(32):
        assert (await _go_edge(dut, i_debug_mode=1, i_parked=1))[0] == 0, "replayed"
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 1)
    assert (await _dmstatus(dut)) & DMSTATUS_HALTED == DMSTATUS_HALTED
    assert await _abstractcs(dut) == (0, 0)
    # A later resume works as usual.
    target = await _prepare_go(dut, resume=True)
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=True)
    assert (await _dmstatus(dut)) & (0b11 << 16) == 0b11 << 16


@cocotb.test()
@cocotb.parametrize(command=(False, True))
async def test_deactivation_edge(dut: Any, command: bool) -> None:
    """Inspect the first inactive cycle, then re-activate and publish a fresh slice."""
    await _setup(dut)
    await _activate_hart(dut)
    await _go_edge(dut, i_slice_all_done=1)
    if command:
        await _prepare_go(dut, resume=False)
        assert int(dut.cmd_state_q.value) == 2  # CmdGo, before registered GO

    def requests() -> tuple[int, int, int]:
        return int(dut.o_haltreq.value), int(dut.o_ndmreset.value), int(dut.o_go.value)

    idle = (0, 0, 0)
    assert requests() == idle
    await _go_edge(
        dut,
        i_dmi_req_valid=1,
        i_dmi_req_op=OP_WRITE,
        i_dmi_req_addr=DM_DMCONTROL,
        i_dmi_req_data=0 if command else 0x8000_0002,
    )
    assert _answer(dut) == (STATUS_OK, 1) and not int(dut.dmactive_q.value)
    first = requests()
    assert first == idle, f"inactive halt/reset/go={first}"
    assert int(dut.cmd_state_q.value) == 0 and int(dut.res_state_q.value) == 0
    await _go_edge(dut, i_dmi_req_valid=0)
    assert requests() == idle
    await _go_edge(dut, i_dmi_req_valid=1, i_dmi_req_data=1)
    assert _answer(dut) == (STATUS_OK, 0) and int(dut.dmactive_q.value)
    assert requests() == idle
    for _ in range(24):
        await _go_edge(dut, i_dmi_req_valid=0, i_slice_all_done=1)
        assert requests() == idle, "request survived reactivation"
    assert int(dut.slice_clean.value) and await _abstractcs(dut) == (0, 0)
    cocotb.log.info(
        "command=%d inactive halt/reset/go=%s then idle through reactivation",
        command,
        first,
    )


@cocotb.test()
@cocotb.parametrize(fields=("resumereq", "halt_reset", "ndmreset"))
async def test_activation_takes_only_dmactive(dut: Any, fields: str) -> None:
    """The activating write ignores its other fields; repeating it applies them (§3.12.2).

    The fields are resumereq on a parked hart, or ndmreset on a running one,
    alone or with haltreq.
    """
    resume = fields == "resumereq"
    control = {
        "resumereq": 0x4000_0001,
        "halt_reset": 0x8000_0003,
        "ndmreset": 0x0000_0003,
    }[fields]
    await _setup(dut)
    await _go_edge(
        dut, i_rst=0, i_debug_mode=int(resume), i_parked=int(resume), i_slice_all_done=1
    )

    def requests() -> tuple[int, int, int]:
        return int(dut.o_haltreq.value), int(dut.o_ndmreset.value), int(dut.o_go.value)

    # Check from the first active cycle: _request returns one cycle after it.
    await _go_edge(
        dut,
        i_dmi_req_valid=1,
        i_dmi_req_op=OP_WRITE,
        i_dmi_req_addr=DM_DMCONTROL,
        i_dmi_req_data=control,
    )
    assert _answer(dut) == (STATUS_OK, 0) and int(dut.dmactive_q.value)
    assert requests() == (0, 0, 0), "activation applied another field"
    await _go_edge(dut, i_dmi_req_valid=0)
    assert _answer(dut) is None, "one request was answered twice"
    # Leave time to publish the park loop, which a halt or resume waits for.
    for _ in range(40):
        assert requests() == (0, 0, 0), "activation applied another field"
        await _go_edge(dut)
    assert int(dut.slice_clean.value) and int(dut.park_ready_q.value)
    assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 1)

    assert await _request(dut, OP_WRITE, DM_DMCONTROL, control) == (STATUS_OK, 1)
    if resume:
        for _ in range(3):
            if int(dut.o_go.value):
                break
            await _go_edge(dut)
        assert requests() == (0, 0, 1)
        assert int(dut.o_go_addr.value) == DEBUG_RESUME_ADDR
        await _complete_go(dut, resume=True)
    else:
        assert requests() == (control >> 31, 1, 0)  # haltreq is bit 31
        assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 3)
        await _request(dut, OP_WRITE, DM_DMCONTROL, 1)
        assert requests() == (0, 0, 0)


@cocotb.test()
@cocotb.parametrize(resume=(False, True), phase=("sync", "staged", "stalled"))
async def test_core_reset_while_go_stalled(dut: Any, resume: bool, phase: str) -> None:
    """Cancel before publication, before GO presentation, or during a stall."""
    await _setup(dut)
    await _activate_hart(dut)
    target = await _prepare_go(dut, resume=resume, publish=phase != "sync")
    state = dut.res_state_q if resume else dut.cmd_state_q
    assert int(state.value) == (1 if phase == "sync" else 2)
    if phase == "stalled":
        for _ in range(2):
            assert await _go_edge(dut) == (1, target)
    assert (await _go_edge(dut, i_core_in_reset=1))[0] == 0
    dut.i_debug_mode.value = 0
    dut.i_parked.value = 0
    await FallingEdge(dut.i_clk)
    assert int(dut.i_core_in_reset.value) and not int(dut.i_debug_mode.value)
    cocotb.log.info(
        "reset=1 mode=0 taken=0 go=%d target=%#x", int(dut.o_go.value), target
    )
    assert not int(dut.o_go.value) and int(state.value) == 0
    assert (await _go_edge(dut, i_core_in_reset=0, i_slice_all_done=1))[0] == 0
    assert not (await _dmstatus(dut)) & (3 << 16)
    assert await _abstractcs(dut) == (0, 0 if resume else CMDERR_HALT_RESUME)
    await _clear_cmderr(dut)
    for _ in range(8):
        assert (await _go_edge(dut, i_debug_mode=1, i_parked=1))[0] == 0
    assert await _prepare_go(dut, resume=resume) == target
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=resume)


@cocotb.test()
@cocotb.parametrize(
    (
        ("resume", "phase"),
        (
            (True, "same_write"),
            (True, "sync"),
            (True, "staged"),
            (True, "stalled"),
            (True, "accepted"),
            (False, "sync"),
            (False, "staged"),
            (False, "stalled"),
        ),
    ),
    ("delay", (1, 3, 9)),
)
async def test_ndmreset_cancels_before_core_reset(
    dut: Any, resume: bool, phase: str, delay: int
) -> None:
    """Setting ndmreset cancels a request, however late the core reset is seen.

    i_core_in_reset follows ndmreset by `delay` clocks: 1 with a common clock,
    3 with independent clocks. The slice becomes clean in between, and a hart
    that accepted a resume leaves Debug Mode. A request still waiting then
    never raises GO, one already due loses it a clock after ndmreset is set,
    and an interrupted resume stays unacknowledged.
    """
    await _setup(dut)
    await _activate_hart(dut)
    # Acknowledge an earlier resume, which only the next resumereq may clear.
    await _prepare_go(dut, resume=True)
    assert await _go_edge(dut) == (1, DEBUG_RESUME_ADDR)
    await _complete_go(dut, resume=True)
    assert int(dut.resumeack_q.value)

    control = 0b11  # ndmreset and dmactive
    target = DEBUG_RESUME_ADDR if resume else DEBUG_ABSTRACT_ADDR
    if phase == "same_write":
        control |= 1 << 30  # resumereq
        assert int(dut.slice_clean.value)
    else:
        publish = phase != "sync"
        assert await _prepare_go(dut, resume=resume, publish=publish) == target
    if phase in ("stalled", "accepted"):
        assert await _go_edge(dut) == (1, target)
    if phase == "accepted":
        assert (await _go_edge(dut, i_go_taken=1))[0] == 0
        await _go_edge(dut, i_go_taken=0, i_parked=0)
    go, _ = await _go_edge(
        dut,
        i_dmi_req_valid=1,
        i_dmi_req_op=OP_WRITE,
        i_dmi_req_addr=DM_DMCONTROL,
        i_dmi_req_data=control,
    )
    assert int(dut.o_ndmreset.value)
    assert go == int(phase in ("staged", "stalled"))
    dut.i_dmi_req_valid.value = 0
    dut.i_slice_all_done.value = 1
    if phase == "accepted":
        dut.i_debug_mode.value = 0
    for clocks in range(1, delay + 1):
        assert (await _go_edge(dut))[0] == 0, f"GO {clocks} clocks after ndmreset"
    for _ in range(4):
        reset = await _go_edge(dut, i_core_in_reset=1, i_debug_mode=0, i_parked=0)
        assert reset[0] == 0, "GO during the core reset"

    # The hart boots and halts again, where a surviving request would show.
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0b11)
    for _ in range(delay):
        assert (await _go_edge(dut))[0] == 0
    for _ in range(4):
        assert (await _go_edge(dut, i_core_in_reset=0))[0] == 0
    for _ in range(8):
        assert (await _go_edge(dut, i_debug_mode=1, i_parked=1))[0] == 0
    status = await _dmstatus(dut)
    assert status & DMSTATUS_HALTED == DMSTATUS_HALTED
    assert status & (0b11 << 16) == (0 if resume else 0b11 << 16), hex(status)
    assert await _abstractcs(dut) == (0, 0 if resume else CMDERR_HALT_RESUME)
    await _clear_cmderr(dut)
    assert await _prepare_go(dut, resume=resume) == target
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=resume)


@cocotb.test()
@cocotb.parametrize(write=("resume", "reset_only", "halt"), stage=RESUME_STAGES)
async def test_ndmreset_write_on_resume_completion(
    dut: Any, write: str, stage: str
) -> None:
    """A write that sets ndmreset on the edge where an earlier resume completes.

    The hart leaves Debug Mode on that edge, so the sequencer acknowledges the
    earlier resume there, whether or not its GO was taken. If the write also has
    resumereq without haltreq, resumeack stays clear. Without resumereq, or with
    haltreq overriding it, the earlier resume stays acknowledged.
    """
    control = {"resume": 0x4000_0003, "reset_only": 3, "halt": 0xC000_0003}[write]
    haltreq = control >> 31
    ack = 0 if write == "resume" else 1
    await _setup(dut)
    await _activate_hart(dut)
    await _start_resume(dut, stage)
    go, _ = await _go_edge(
        dut,
        i_go_taken=0,
        i_parked=0,
        i_debug_mode=0,
        i_dmi_req_valid=1,
        i_dmi_req_op=OP_WRITE,
        i_dmi_req_addr=DM_DMCONTROL,
        i_dmi_req_data=control,
    )
    assert go == 0 and int(dut.o_ndmreset.value)
    assert int(dut.res_state_q.value) == 0, "the completed resume was not retired"
    assert int(dut.resumeack_q.value) == ack
    dut.i_dmi_req_valid.value = 0
    # The core reset is seen three clocks later, as with independent clocks.
    for _ in range(3):
        assert (await _go_edge(dut))[0] == 0
    for _ in range(4):
        assert (await _go_edge(dut, i_core_in_reset=1))[0] == 0
    # Release, keeping haltreq set through it.
    release = (haltreq << 31) | 1
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, release) == (STATUS_OK, 3)
    for _ in range(3):
        assert (await _go_edge(dut))[0] == 0
    # The slice is published at this point, also for a resume that never saw it.
    for _ in range(4):
        assert (await _go_edge(dut, i_core_in_reset=0, i_slice_all_done=1))[0] == 0
    status = await _dmstatus(dut)
    assert status & (0b11 << 16) == ack * (0b11 << 16), hex(status)
    assert status & DMSTATUS_RUNNING == DMSTATUS_RUNNING, hex(status)
    assert int(dut.o_haltreq.value) == haltreq
    # The hart halts, and a fresh resume works.
    for _ in range(8):
        assert (await _go_edge(dut, i_debug_mode=1, i_parked=1))[0] == 0
    assert (await _dmstatus(dut)) & DMSTATUS_HALTED == DMSTATUS_HALTED
    if haltreq:
        assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 1)
    assert await _prepare_go(dut, resume=True) == DEBUG_RESUME_ADDR
    assert await _go_edge(dut) == (1, DEBUG_RESUME_ADDR)
    await _complete_go(dut, resume=True)
    assert (await _dmstatus(dut)) & (0b11 << 16) == 0b11 << 16


@cocotb.test()
@cocotb.parametrize(take=("write_edge", "next_edge"))
async def test_ndmreset_and_command_take(dut: Any, take: str) -> None:
    """The hart takes a command's GO on the ndmreset write or one clock later.

    A take on the write's edge is accepted: the command stays busy through the
    reset and completes when the hart parks again. A take one clock later,
    with ndmreset set, is cancelled and the command ends with cmderr 4.
    """
    accepted = take == "write_edge"
    await _setup(dut)
    await _activate_hart(dut)
    await _prepare_go(dut, resume=False)
    assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
    go, _ = await _go_edge(
        dut,
        i_go_taken=int(accepted),
        i_dmi_req_valid=1,
        i_dmi_req_op=OP_WRITE,
        i_dmi_req_addr=DM_DMCONTROL,
        i_dmi_req_data=3,
    )
    assert int(dut.o_ndmreset.value)
    assert go == int(not accepted), "GO reads 1 on the first ndmreset clock"
    dut.i_dmi_req_valid.value = 0
    if not accepted:
        assert (await _go_edge(dut, i_go_taken=1))[0] == 0
    assert (await _go_edge(dut, i_go_taken=0, i_parked=0))[0] == 0
    state = (1, 0) if accepted else (0, CMDERR_HALT_RESUME)
    assert await _abstractcs(dut) == state
    # The core resets, then ndmreset is released.
    for _ in range(4):
        assert (await _go_edge(dut, i_core_in_reset=1, i_debug_mode=0))[0] == 0
    assert await _abstractcs(dut) == state
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 3)
    for _ in range(4):
        assert (await _go_edge(dut, i_core_in_reset=0))[0] == 0
    assert await _abstractcs(dut) == state
    # The hart halts and parks again, which completes an accepted command.
    for _ in range(4):
        assert (await _go_edge(dut, i_debug_mode=1, i_parked=1))[0] == 0
    assert await _abstractcs(dut) == (0, 0 if accepted else CMDERR_HALT_RESUME)
    await _clear_cmderr(dut)
    assert await _prepare_go(dut, resume=False) == DEBUG_ABSTRACT_ADDR
    assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
    await _complete_go(dut, resume=False)
    assert await _abstractcs(dut) == (0, 0)


@cocotb.test()
@cocotb.parametrize(release=("publish", "cancel", "deactivate", "run"))
async def test_first_halt_on_reset_release(dut: Any, release: str) -> None:
    """Keep reset or halt asserted until the hart can fetch its first park word."""
    await _setup(dut)
    await _go_edge(dut, i_rst=0, i_slice_req_ready=0)
    halt = 1 << 31
    await _request(dut, OP_WRITE, DM_DMCONTROL, 1)
    await _request(dut, OP_WRITE, DM_DMCONTROL, halt | 3)
    assert dut.o_ndmreset.value and not dut.o_haltreq.value
    control = 1 if release == "run" else halt | 1
    await _request(dut, OP_WRITE, DM_DMCONTROL, control)
    assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 1)
    if release == "run":
        assert not dut.o_ndmreset.value and not dut.o_haltreq.value
        return

    # The DMI request bit has cleared. The physical reset must bridge
    # the delay to first publication even without core reset feedback.
    assert dut.o_ndmreset.value and not dut.o_haltreq.value
    assert await _dmstatus(dut) & DMSTATUS_UNAVAIL == DMSTATUS_UNAVAIL
    if release != "publish":
        await _request(dut, OP_WRITE, DM_DMCONTROL, int(release == "cancel"))
        assert not dut.o_ndmreset.value and not dut.o_haltreq.value
        return

    await _go_edge(dut, i_slice_req_ready=1, i_slice_all_done=0)
    await _drain_slice(dut)
    assert dut.o_ndmreset.value and not dut.o_haltreq.value
    dut.i_slice_all_done.value = 1
    for _ in range(8):
        await FallingEdge(dut.i_clk)
        if not dut.o_ndmreset.value:
            assert dut.o_haltreq.value, "released reset without the requested halt"
            return
    raise AssertionError("reset held after the park word was published")


@cocotb.test()
@cocotb.parametrize(order=("halt_first", "reset_first"))
@cocotb.parametrize(release=("publish", "cancel", "deactivate"))
async def test_first_halt_on_independent_core_reset(
    dut: Any, order: str, release: str
) -> None:
    """Hold off an independent core reset (SYSRESET or fabric reset) until publication."""
    await _setup(dut)
    await _go_edge(dut, i_rst=0, i_slice_req_ready=0, i_core_in_reset=0)
    halt = 1 << 31
    await _request(dut, OP_WRITE, DM_DMCONTROL, 1)
    if order == "halt_first":
        await _request(dut, OP_WRITE, DM_DMCONTROL, halt | 1)
        # Ordinary first halt on a running hart must not assert reset.
        assert not dut.o_ndmreset.value and not dut.o_haltreq.value
        await _go_edge(dut, i_core_in_reset=1)
    else:
        await _go_edge(dut, i_core_in_reset=1)
        await _request(dut, OP_WRITE, DM_DMCONTROL, halt | 1)

    assert dut.o_ndmreset.value and not dut.o_haltreq.value
    # Drop the independent reset input; physical reset stays held while
    # dmcontrol.ndmreset readback stays clear.
    await _go_edge(dut, i_core_in_reset=0)
    assert dut.o_ndmreset.value and not dut.o_haltreq.value
    assert await _request(dut, OP_READ, DM_DMCONTROL) == (STATUS_OK, 1)
    assert await _dmstatus(dut) & DMSTATUS_UNAVAIL == DMSTATUS_UNAVAIL
    if release != "publish":
        await _request(dut, OP_WRITE, DM_DMCONTROL, int(release == "cancel"))
        assert not dut.o_ndmreset.value and not dut.o_haltreq.value
        return

    await _go_edge(dut, i_slice_req_ready=1, i_slice_all_done=0)
    await _drain_slice(dut)
    assert dut.o_ndmreset.value and not dut.o_haltreq.value
    dut.i_slice_all_done.value = 1
    for _ in range(8):
        await FallingEdge(dut.i_clk)
        if not dut.o_ndmreset.value:
            assert dut.o_haltreq.value, "released reset without the requested halt"
            return
    raise AssertionError("reset held after the park word was published")


@cocotb.test()
async def test_first_halt_before_park_write(dut: Any) -> None:
    """Hold i_slice_req_ready low from activation and assert haltreq before word 0 drains."""
    await _setup(dut)
    await _go_edge(
        dut,
        i_rst=0,
        i_debug_mode=0,
        i_parked=0,
        i_slice_req_ready=0,
        i_slice_all_done=1,  # Writer idle until the first acceptance.
    )
    assert not int(dut.dmactive_q.value) and not int(dut.o_haltreq.value)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 31) | 1) == (STATUS_OK, 0)
    assert int(dut.dmactive_q.value) and not int(dut.o_haltreq.value)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, (1 << 31) | 1) == (STATUS_OK, 1)
    assert int(dut.o_slice_req_valid.value) and not int(dut.slice_clean.value)
    park_word = int(dut.o_slice_word_addr.value)
    park_data = int(dut.o_slice_data.value)
    assert (park_word << 2) == 0x17C00 and park_data == 0x0000_006F

    for _ in range(8):
        await FallingEdge(dut.i_clk)
        assert int(dut.o_slice_req_valid.value) and not int(dut.i_slice_req_ready.value)
        assert int(dut.o_slice_word_addr.value) == park_word
        assert not int(dut.o_haltreq.value), "halt before word 0 accepted"

    await _go_edge(dut, i_slice_req_ready=1, i_slice_all_done=0)
    for _ in range(40):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_haltreq.value), "halt before slice publication"
        if not int(dut.o_slice_req_valid.value):
            break
    else:
        raise AssertionError("slice words did not drain after release")
    for _ in range(8):
        await FallingEdge(dut.i_clk)
        assert not int(dut.o_haltreq.value), "writer still has outstanding requests"
    await _go_edge(dut, i_slice_all_done=1)
    assert int(dut.slice_clean.value) and int(dut.o_haltreq.value)
    await _go_edge(dut, i_debug_mode=1, i_parked=1)
    # Subsequent program-buffer writes must not interrupt a held halt.
    assert await _request(dut, OP_WRITE, 0x20, 0x13) == (STATUS_OK, 0)
    await _go_edge(dut, i_slice_all_done=0)
    assert not int(dut.slice_clean.value) and int(dut.o_haltreq.value)
    assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 1)
    assert not int(dut.o_haltreq.value)
    target = await _prepare_go(dut, resume=False)
    assert await _go_edge(dut) == (1, target)
    await _complete_go(dut, resume=False)
    assert await _abstractcs(dut) == (0, 0)
    cocotb.log.info(
        "Published park word %#x at %#x before halt", park_data, park_word << 2
    )


@cocotb.test()
@cocotb.parametrize(stage=RESUME_STAGES, halt=(False, True))
async def test_resume_request_on_completion(dut: Any, stage: str, halt: bool) -> None:
    """Only the last effective request owns the acknowledgement."""
    await _setup(dut)
    await _activate_hart(dut)
    await _start_resume(dut, stage)
    # The hart is already running when the DM observes the earlier DRET.
    # A second resume clears both status bits unless haltreq suppresses it.
    go, _ = await _go_edge(
        dut,
        i_go_taken=0,
        i_parked=0,
        i_debug_mode=0,
        i_dmi_req_valid=1,
        i_dmi_req_op=OP_WRITE,
        i_dmi_req_addr=DM_DMCONTROL,
        i_dmi_req_data=0x4000_0001 | (int(halt) << 31),
    )
    assert not go and _answer(dut) == (STATUS_OK, 1)
    dut.i_dmi_req_valid.value = 0
    status = await _dmstatus(dut)
    ack = 0b11 << 16
    assert status & DMSTATUS_RUNNING == DMSTATUS_RUNNING, hex(status)
    assert status & ack == (ack if halt else 0), hex(status)
    # Let any stalled publication finish, then present a later halt.
    for _ in range(8):
        go, _ = await _go_edge(dut, i_debug_mode=1, i_parked=1, i_slice_all_done=1)
        assert not go, "resume replayed after halt"
    status = await _dmstatus(dut)
    assert status & DMSTATUS_HALTED == DMSTATUS_HALTED, hex(status)
    assert status & ack == (ack if halt else 0), hex(status)


@cocotb.test()
async def test_published_instructions(dut: Any) -> None:
    """Check each slice write before the hart can run an abstract command."""
    await _setup(dut)

    async def drain(start: int, words: list[int]) -> None:
        # Stall every word for one edge, then accept it.
        for index, word in enumerate(words, start):
            for ready in (0, 1):
                dut.i_slice_req_ready.value = ready
                assert not dut.o_go.value and dut.o_slice_req_valid.value
                assert int(dut.o_slice_word_addr.value) == (0x17C00 >> 2) + index
                assert int(dut.o_slice_data.value) == word, (index, hex(word))
                await FallingEdge(dut.i_clk)
        assert not dut.o_go.value and not dut.o_slice_req_valid.value
        dut.i_slice_req_ready.value = 0

    # The hart already in Debug Mode keeps its park loop on reactivation.
    image = (
        [0x0000_006F, INSN_NOP]
        + [INSN_EBREAK] * 3
        + [0] * 8
        + [INSN_EBREAK, 0x7B20_0073, INSN_EBREAK]
    )
    for parked in (0, 1):
        await _go_edge(dut, i_rst=1, i_slice_req_ready=0, i_slice_all_done=0)
        await _go_edge(dut, i_rst=0, i_debug_mode=parked, i_parked=parked)
        assert await _request(dut, OP_WRITE, DM_DMCONTROL, 1) == (STATUS_OK, 0)
        start = 2 if parked else 0
        await drain(start, image[start:])

    for index in range(8):
        assert await _request(dut, OP_WRITE, 0x20 + index, INSN_NOP) == (STATUS_OK, 0)
    await drain(5, [INSN_NOP] * 8)

    # Read xN by writing it to ddata. Write xN by reading ddata.
    # With transfer clear, write, aarsize and regno do not describe a
    # register operation (§3.6.1.1). Even a 128-bit non-GPR is ignored.
    transfers = [(0, INSN_NOP), (0x0041_FFFF, INSN_NOP)]
    # Capability sizes require an integer register and an RVY build.
    refused = (0x0042_07B1, 0x0073_1020) if RVY else (0x0042_101F, 0x0043_101F)
    for command in refused:
        await _request(dut, OP_WRITE, DM_COMMAND, command | COMMAND_POSTEXEC)
        assert await _abstractcs(dut) == (0, 2), hex(command)
        assert not dut.o_slice_req_valid.value and not dut.o_go.value
        await _clear_cmderr(dut)
    for reg in range(32):
        transfers.extend(
            [
                (0x0022_1000 + reg, csrw(CSR_DDATA, reg)),  # read 32
                (0x0032_1000 + reg, csrw(CSR_DDATA, reg)),  # read 64
                (0x0033_1000 + reg, csrr(reg, CSR_DDATA)),  # write 64
            ]
        )
        if RVY:
            for size in (4, 7):
                transfers.extend(
                    [
                        ((size << 20) | (0x0002_1000 + reg), csrw(CSR_DDATA, reg)),
                        ((size << 20) | (0x0003_1000 + reg), csrr(reg, CSR_DDATA)),
                    ]
                )
    for command, instruction in transfers:
        for postexec in (0, COMMAND_POSTEXEC):
            await _go_edge(dut, i_slice_all_done=0)
            assert await _request(dut, OP_WRITE, DM_COMMAND, command | postexec) == (
                STATUS_OK,
                0,
            )
            tail = INSN_NOP if postexec else INSN_EBREAK
            aarsize = (command >> 20) & 7
            write_ack = (
                RVY
                and bool(postexec)
                and bool(command & (1 << 17))
                and bool(command & (1 << 16))
                and aarsize != 7
            )
            a1 = csrw(CSR_DDATA, 0) if write_ack else tail
            await drain(2, [instruction, a1, tail])
            assert (await _go_edge(dut, i_slice_all_done=1))[0] == 0
            assert await _go_edge(dut) == (1, DEBUG_ABSTRACT_ADDR)
            await _complete_go(dut, resume=False)


# ============================================================================
# RVY: capability-wide data registers and the views of ddata
# ============================================================================
# riscv-cheri debug-integration.adoc, "Abstract Commands". The bench plays the
# hart: it reads what the module presents as ddata (o_data: capability tag,
# metadata, address) and writes ddata back (i_data_wdata, same layout).

DM_DATA1, DM_DATA2, DM_DATA3, DM_DATA4, DM_DATA9, DM_DATA10 = 5, 6, 7, 8, 13, 14
CMDERR_BUSY, CMDERR_NOT_SUPPORTED = 1, 2
# The Infinite capability's metadata (riscv_pkg::YRootMeta, P set in the
# hybrid build), the same without the system-register permission, and with a
# reserved bit set (bit 53), which fails the integrity check.
ROOT_META = _ROOT_META
NO_ASR_META = ROOT_META & ~(1 << 49)
MALFORMED_META = ROOT_META | (1 << 53)
ADDR = 0x0000_0000_8000_1234
X8 = 0x1008


async def _write(dut: Any, addr: int, data: int) -> None:
    """One DMI write; the answer's data is the register's value before it."""
    status, _ = await _request(dut, OP_WRITE, addr, data)
    assert status == STATUS_OK


def _access(
    aarsize: int, *, write: bool, regno: int = X8, postexec: bool = False
) -> int:
    return (
        (aarsize << 20) | (int(postexec) << 18) | (1 << 17) | (int(write) << 16) | regno
    )


def _pack(addr: int, meta: int, tag: int) -> int:
    return (tag << 128) | (meta << 64) | addr


async def _set_data(dut: Any, addr: int, meta: int, tag_word: int) -> None:
    for reg, word in (
        (DM_DATA0, addr & 0xFFFF_FFFF),
        (DM_DATA1, addr >> 32),
        (DM_DATA2, meta & 0xFFFF_FFFF),
        (DM_DATA3, meta >> 32),
        (DM_DATA10, tag_word),
    ):
        await _write(dut, reg, word)


async def _get_data(dut: Any) -> tuple[int, int, int]:
    words = []
    for reg in (DM_DATA0, DM_DATA1, DM_DATA2, DM_DATA3, DM_DATA10):
        status, word = await _request(dut, OP_READ, reg)
        assert status == STATUS_OK
        words.append(word)
    return words[0] | (words[1] << 32), words[2] | (words[3] << 32), words[4]


async def _cmderr(dut: Any) -> int:
    status, abstractcs = await _request(dut, OP_READ, DM_ABSTRACTCS)
    assert status == STATUS_OK
    assert not (abstractcs >> 12) & 1, "a command is still busy"
    return (abstractcs >> 8) & 7


def _expected_abstract_words(command: int) -> tuple[int, int, int]:
    """Return the expected (a0, a1, a2) slice words for an accepted command."""
    transfer = bool(command & (1 << 17))
    write = bool(command & (1 << 16))
    postexec = bool(command & (1 << 18))
    aarsize = (command >> 20) & 7
    reg = command & 0x1F
    if transfer:
        a0 = csrr(reg, CSR_DDATA) if write else csrw(CSR_DDATA, reg)
    else:
        a0 = INSN_NOP
    tail = INSN_NOP if postexec else INSN_EBREAK
    write_ack = RVY and postexec and transfer and write and aarsize != 7
    a1 = csrw(CSR_DDATA, 0) if write_ack else tail
    return a0, a1, tail


async def _run_command(dut: Any, command: int, hart_write: int | None = None) -> int:
    """Run one accepted command to completion; return ddata as the hart saw it.

    With ``hart_write`` the hart writes that value to ddata when the published
    a0 word is a CSR write to ddata or postexec enters the program buffer.
    """
    await _go_edge(dut, i_slice_all_done=0, i_slice_req_ready=0)
    await _write(dut, DM_COMMAND, command)
    published = await _drain_slice_words(dut)
    expected_words = _expected_abstract_words(command)
    actual_words = (published.get(2), published.get(3), published.get(4))
    assert actual_words == expected_words, (
        f"command {command:#x} published a0..a2 {actual_words} != {expected_words}"
    )
    await _go_edge(dut, i_slice_all_done=1)
    for _ in range(4):
        if (await _go_edge(dut))[0]:
            break
    else:
        raise AssertionError(f"command {command:#x} was not started")
    seen = int(dut.o_data.value)
    await _go_edge(dut, i_go_taken=1)
    await _go_edge(dut, i_go_taken=0, i_parked=0)
    a0, a1, a2 = published[2], published[3], published[4]
    if a1 == csrw(CSR_DDATA, 0):
        await _go_edge(dut, i_data_we=1, i_data_wdata=0)
        await _go_edge(dut, i_data_we=0)
    if hart_write is not None:
        a0_writes_ddata = (a0 & 0xFFF0_7FFF) == csrw(CSR_DDATA, 0)
        enters_progbuf = (a1 in (INSN_NOP, csrw(CSR_DDATA, 0))) and (a2 == INSN_NOP)
        assert a0_writes_ddata or enters_progbuf, (
            f"command {command:#x} published {(a0, a1, a2)} cannot write ddata"
        )
        await _go_edge(dut, i_data_we=1, i_data_wdata=hart_write)
        await _go_edge(dut, i_data_we=0)
    await _go_edge(dut, i_parked=1)
    for _ in range(4):
        await _go_edge(dut)
    assert await _cmderr(dut) == 0, f"command {command:#x} ended with an error"
    return seen


async def _refused(dut: Any, command: int) -> None:
    await _write(dut, DM_COMMAND, command)
    assert await _cmderr(dut) == CMDERR_NOT_SUPPORTED, (
        f"command {command:#x} was accepted"
    )
    await _write(dut, DM_ABSTRACTCS, 7 << 8)
    assert await _cmderr(dut) == 0


async def _drain_slice_words(dut: Any) -> dict[int, int]:
    """Accept every pending slice write and return {slice_index: word}."""
    published: dict[int, int] = {}
    base = 0x17C00 >> 2
    dut.i_slice_req_ready.value = 1
    for _ in range(40):
        assert not int(dut.o_go.value), "GO preceded slice publication"
        if not int(dut.o_slice_req_valid.value):
            return published
        idx = int(dut.o_slice_word_addr.value) - base
        published[idx] = int(dut.o_slice_data.value)
        await FallingEdge(dut.i_clk)
    raise AssertionError("slice words did not drain")


if RVY:

    @cocotb.test()
    async def test_rvy_register_read_preserves_other_data_words(dut: Any) -> None:
        """A register read updates only its arg0 words and rechecks the composite."""
        reg_addr = 0x0000_0000_8000_1230
        before_hi = 0x1122_3344
        before_addr = (before_hi << 32) | 0x5566_7788
        narrow_addr = (before_hi << 32) | (reg_addr & 0xFFFF_FFFF)
        # EF=1, E=0, B=0x3002, T=0x0001: valid at 0xFFFF_FFFF_FFFF_3002, above root
        # at 0xFFFF_FFFF_FFFF_F002 (which differs in data0 alone).
        wrap_meta = (
            (ROOT_META & ~((1 << 27) - 1)) | (1 << 26) | (0x600 << 3) | 2 | (1 << 14)
        )
        await _setup(dut)
        await _activate_hart(dut)

        async def run_read(
            aarsize: int,
            *,
            postexec: bool,
            hart_val: int,
        ) -> tuple[int | None, tuple[int, int, int]]:
            cmd = _access(aarsize, write=False, postexec=postexec)
            await _go_edge(dut, i_slice_all_done=0, i_slice_req_ready=0)
            await _write(dut, DM_COMMAND, cmd)
            published = await _drain_slice_words(dut)
            assert published[2] == csrw(CSR_DDATA, X8 & 0x1F)
            assert published[3] == (INSN_NOP if postexec else INSN_EBREAK)
            assert published[4] == (INSN_NOP if postexec else INSN_EBREAK)
            await _go_edge(dut, i_slice_all_done=1)
            for _ in range(4):
                if (await _go_edge(dut))[0]:
                    break
            else:
                raise AssertionError(f"command {cmd:#x} did not raise GO")
            await _go_edge(dut, i_go_taken=1)
            await _go_edge(dut, i_go_taken=0, i_parked=0)
            # Execute decoded a0: csrw ddata, x8.
            await _go_edge(dut, i_data_we=1, i_data_wdata=hart_val)
            await _go_edge(dut, i_data_we=0)
            progbuf_seen = None
            if postexec:
                # One cycle for the staged capability check on the new composite.
                await _go_edge(dut)
                progbuf_seen = int(dut.o_data.value)
            await _go_edge(dut, i_parked=1)
            for _ in range(4):
                await _go_edge(dut)
            assert await _cmderr(dut) == 0
            return progbuf_seen, await _get_data(dut)

        # Preserve words outside arg0: data1=0x11223344, meta=NO_ASR_META,
        # data10=1; read x8 with address 0x80001230 at sizes 2, 3, 4 and 7
        # with either postexec setting.
        x8_val = _pack(reg_addr, ROOT_META, 1)
        for postexec in (False, True):
            for aarsize, exp_dmi in (
                (2, (narrow_addr, NO_ASR_META, 1)),
                (3, (reg_addr, NO_ASR_META, 1)),
                (4, (reg_addr, ROOT_META, 1)),
                (7, (reg_addr, ROOT_META, 1)),
            ):
                await _set_data(dut, before_addr, NO_ASR_META, 1)
                seen, dmi = await run_read(aarsize, postexec=postexec, hart_val=x8_val)
                assert dmi == exp_dmi, (
                    f"postexec={postexec} aarsize={aarsize} dmi={dmi!r} != {exp_dmi!r}"
                )
                if postexec:
                    assert seen == _pack(*exp_dmi), (
                        f"postexec aarsize={aarsize} o_data={seen:#x}"
                    )

        # Recheck on malformed and above-root composites: data10 stays 1 over DMI,
        # while the hart receives tag 0.
        for aarsize, init_addr, init_meta, reg_val, exp_addr, exp_meta in (
            (
                2,
                before_addr,
                MALFORMED_META,
                x8_val,
                narrow_addr,
                MALFORMED_META,
            ),
            (
                3,
                before_addr,
                MALFORMED_META,
                x8_val,
                reg_addr,
                MALFORMED_META,
            ),
            (
                4,
                before_addr,
                NO_ASR_META,
                _pack(reg_addr, MALFORMED_META, 0),
                reg_addr,
                MALFORMED_META,
            ),
            (
                4,
                before_addr,
                NO_ASR_META,
                _pack(reg_addr, ROOT_META | (1 << 17), 0),
                reg_addr,
                ROOT_META | (1 << 17),
            ),
            (
                2,
                0xFFFF_FFFF_FFFF_3002,
                wrap_meta,
                _pack(0x0000_0000_FFFF_F002, ROOT_META, 1),
                0xFFFF_FFFF_FFFF_F002,
                wrap_meta,
            ),
            (
                3,
                0x0000_0000_0000_3002,
                wrap_meta,
                _pack(0xFFFF_FFFF_FFFF_F002, ROOT_META, 1),
                0xFFFF_FFFF_FFFF_F002,
                wrap_meta,
            ),
        ):
            await _set_data(dut, init_addr, init_meta, 1)
            seen, dmi = await run_read(aarsize, postexec=True, hart_val=reg_val)
            assert dmi == (exp_addr, exp_meta, 1), f"aarsize={aarsize} dmi={dmi!r}"
            assert seen == _pack(exp_addr, exp_meta, 0), (
                f"aarsize={aarsize} composite tag was not suppressed: {seen:#x}"
            )

    @cocotb.test()
    async def test_rvy_data_register_map(dut: Any) -> None:
        """Eleven data registers: datacount is 11 and data2..data10 read and write."""
        await _setup(dut)
        await _activate_hart(dut)
        assert len(dut.o_data) == 129 and len(dut.i_data_wdata) == 129
        status, abstractcs = await _request(dut, OP_READ, DM_ABSTRACTCS)
        assert status == STATUS_OK and abstractcs & 0xF == 11, (
            f"abstractcs {abstractcs:#x}"
        )
        assert (abstractcs >> 24) & 0x1F == 8, "progbufsize changed"
        status, hartinfo = await _request(dut, OP_READ, 0x12)
        assert status == STATUS_OK and hartinfo == (2 << 20) | (1 << 12) | 0x7B4, (
            f"hartinfo {hartinfo:#x}"
        )
        for reg in range(DM_DATA0, DM_DATA10 + 1):
            await _write(dut, reg, 0xA5A5_0000 | reg)
        for reg in range(DM_DATA0, DM_DATA10 + 1):
            assert await _request(dut, OP_READ, reg) == (STATUS_OK, 0xA5A5_0000 | reg)
        # 0x0f is data11, which does not exist.
        await _write(dut, 0x0F, 0xFFFF_FFFF)
        assert await _request(dut, OP_READ, 0x0F) == (STATUS_OK, 0)
        # Deactivation clears them.
        await _write(dut, DM_DMCONTROL, 0)
        await _write(dut, DM_DMCONTROL, 1)
        for reg in range(DM_DATA0, DM_DATA10 + 1):
            assert await _request(dut, OP_READ, reg) == (STATUS_OK, 0)

    @cocotb.test()
    async def test_rvy_transfer_sizes(dut: Any) -> None:
        """Capability-wide sizes are accepted for integer registers only."""
        await _setup(dut)
        await _activate_hart(dut)
        for aarsize in (2, 3, 4, 7):
            await _run_command(dut, _access(aarsize, write=False))
        for aarsize in (3, 4, 7):
            await _run_command(dut, _access(aarsize, write=True))
        await _refused(dut, _access(2, write=True))
        for aarsize in (0, 1, 5, 6):
            await _refused(dut, _access(aarsize, write=False))
            await _refused(dut, _access(aarsize, write=True))
        for aarsize in (4, 7):
            await _refused(dut, _access(aarsize, write=False, regno=0x7B1))  # dpc
            await _refused(dut, _access(aarsize, write=True, regno=0x1020))  # f0

    @cocotb.test()
    async def test_rvy_ddata_view_follows_the_command(dut: Any) -> None:
        """What the hart reads from ddata: tag and metadata by transfer size."""
        await _setup(dut)
        await _activate_hart(dut)
        await _set_data(dut, ADDR, ROOT_META, 1)
        # Full capability access moves all of it.
        assert await _run_command(dut, _access(7, write=True)) == _pack(
            ADDR, ROOT_META, 1
        )
        # The data registers are as the debugger wrote them after a write.
        assert await _get_data(dut) == (ADDR, ROOT_META, 1)
        # A 128-bit write moves the metadata and never a tag.
        assert await _run_command(dut, _access(4, write=True)) == _pack(
            ADDR, ROOT_META, 0
        )
        # A 64-bit write moves the address alone.
        assert await _run_command(dut, _access(3, write=True)) == _pack(ADDR, 0, 0)
        # So does a 64-bit write followed by the program buffer.
        assert await _run_command(dut, _access(3, write=True, postexec=True)) == _pack(
            ADDR, 0, 0
        )
        # The program buffer alone sees the whole capability.
        assert await _run_command(dut, 1 << 18) == _pack(ADDR, ROOT_META, 1)
        assert await _run_command(dut, 0) == _pack(ADDR, ROOT_META, 1)
        # Only bit 0 of data10 is the tag.
        await _set_data(dut, ADDR, ROOT_META, 0xFFFF_FFFE)
        assert await _run_command(dut, _access(7, write=True)) == _pack(
            ADDR, ROOT_META, 0
        )

    @cocotb.test()
    async def test_rvy_tag_needs_a_capability_within_the_root(dut: Any) -> None:
        """A debugger's tag reaches the hart only on a well-formed subset of the root."""
        await _setup(dut)
        await _activate_hart(dut)
        # E=52 with nonzero T[11:0] is well formed but extends past 2**64.
        for meta, tag in (
            (ROOT_META, 1),
            (NO_ASR_META, 1),
            (MALFORMED_META, 0),
            (ROOT_META | (1 << 17), 0),
        ):
            await _set_data(dut, ADDR, meta, 1)
            seen = await _run_command(dut, _access(7, write=True))
            assert seen == _pack(ADDR, meta, tag), (
                f"metadata {meta:#x}: ddata {seen:#x}"
            )
            seen = await _run_command(dut, 1 << 18)
            assert seen == _pack(ADDR, meta, tag), (
                f"metadata {meta:#x}: ddata {seen:#x}"
            )

    @cocotb.test()
    async def test_rvy_hart_write_fills_the_data_registers(dut: Any) -> None:
        """A register read updates only its arg0 words and leaves the rest intact.

        Sizes 2, 3 and 4 replace data0, data0–1 and data0–3 respectively.
        Size 7 also updates data10. A program-buffer write to ddata replaces
        all five words with or without a preceding transfer.
        """
        other = 0x0123_4567_89AB_CDEF
        written = _pack(other, NO_ASR_META, 1)
        before = 0xFEDC_BA98_0000_0000 | ADDR
        narrow = (before & ~0xFFFF_FFFF) | (other & 0xFFFF_FFFF)
        await _setup(dut)
        await _activate_hart(dut)
        for command, expected, untagged_data10 in (
            (_access(7, write=False), (other, NO_ASR_META, 1), 0),
            (_access(4, write=False), (other, NO_ASR_META, 0xFFFF_FFFF), 0xFFFF_FFFF),
            (_access(3, write=False), (other, ROOT_META, 0xFFFF_FFFF), 0xFFFF_FFFF),
            (_access(2, write=False), (narrow, ROOT_META, 0xFFFF_FFFF), 0xFFFF_FFFF),
            (1 << 18, (other, NO_ASR_META, 1), 0),
        ):
            await _set_data(dut, before, ROOT_META, 0xFFFF_FFFF)
            await _write(dut, DM_DATA4, 0x4444_4444)
            await _write(dut, DM_DATA9, 0x9999_9999)
            await _run_command(dut, command, hart_write=written)
            assert await _get_data(dut) == expected, f"command {command:#x}"
            # An untagged value read whole clears data10; smaller reads leave it alone.
            await _run_command(dut, command, hart_write=_pack(other, NO_ASR_META, 0))
            assert (await _get_data(dut))[2] == untagged_data10, f"command {command:#x}"
            # The argument words no transfer uses are left alone.
            assert await _request(dut, OP_READ, DM_DATA4) == (STATUS_OK, 0x4444_4444)
            assert await _request(dut, OP_READ, DM_DATA9) == (STATUS_OK, 0x9999_9999)

    @cocotb.test()
    async def test_rvy_data_registers_are_busy_during_a_command(dut: Any) -> None:
        """An access to data2..data10 while a command runs is cmderr 1 and has no effect."""
        for reg, op in (
            (DM_DATA2, OP_WRITE),
            (DM_DATA10, OP_WRITE),
            (DM_DATA3, OP_READ),
        ):
            await _setup(dut)
            await _activate_hart(dut)
            await _set_data(dut, ADDR, ROOT_META, 1)
            await _go_edge(dut, i_slice_all_done=0)
            await _write(dut, DM_COMMAND, _access(7, write=True))
            status, _ = await _request(dut, op, reg, 0xDEAD_BEEF)
            assert status == STATUS_OK
            await _drain_slice(dut)
            await _go_edge(dut, i_slice_all_done=1)
            for _ in range(4):
                if (await _go_edge(dut))[0]:
                    break
            else:
                raise AssertionError("command did not raise GO")
            assert int(dut.o_data.value) == _pack(ADDR, ROOT_META, 1)
            await _go_edge(dut, i_go_taken=1)
            await _go_edge(dut, i_go_taken=0, i_parked=0)
            await _go_edge(dut, i_parked=1)
            for _ in range(4):
                await _go_edge(dut)
            status, abstractcs = await _request(dut, OP_READ, DM_ABSTRACTCS)
            assert (abstractcs >> 8) & 7 == CMDERR_BUSY, f"abstractcs {abstractcs:#x}"
            assert await _get_data(dut) == (ADDR, ROOT_META, 1)

    @cocotb.test()
    async def test_rvy_postexec_uses_full_ddata_view(dut: Any) -> None:
        """The transfer size governs a0 only; postexec reads and writes full ddata."""
        other = 0x0123_4567_89AB_CDEF
        cap_val = _pack(other, NO_ASR_META, 1)
        before = 0xFEDC_BA98_0000_0000 | ADDR
        narrow = (before & ~0xFFFF_FFFF) | (ADDR & 0xFFFF_FFFF)
        ack_insn = csrw(CSR_DDATA, 0)
        await _setup(dut)
        await _activate_hart(dut)

        async def start_cmd(
            command: int,
            *,
            autoexec_addr: int | None = None,
            autoexec_data: int | None = None,
        ) -> tuple[int, dict[int, int]]:
            await _go_edge(dut, i_slice_all_done=0, i_slice_req_ready=0)
            if autoexec_addr is None:
                await _write(dut, DM_COMMAND, command)
            else:
                trigger_data = (
                    ADDR & 0xFFFF_FFFF if autoexec_data is None else autoexec_data
                )
                await _write(dut, autoexec_addr, trigger_data)
            published = await _drain_slice_words(dut)
            expected_words = _expected_abstract_words(command)
            actual_words = (published.get(2), published.get(3), published.get(4))
            assert actual_words == expected_words, (
                f"command {command:#x} published a0..a2 "
                f"{actual_words} != {expected_words}"
            )
            await _go_edge(dut, i_slice_all_done=1)
            for _ in range(4):
                if (await _go_edge(dut))[0]:
                    break
            else:
                raise AssertionError(f"command {command:#x} was not started")
            seen_a0 = int(dut.o_data.value)
            await _go_edge(dut, i_go_taken=1)
            await _go_edge(dut, i_go_taken=0, i_parked=0)
            return seen_a0, published

        async def exec_published_a0_a1(
            published: dict[int, int],
            *,
            hart_write: int | None = None,
            stall_a0: bool = False,
            expect_a0_view: int | None = None,
        ) -> None:
            """Model the hart executing the published a0..a2 slice words."""
            a0 = published[2]
            a1 = published[3]
            a2 = published[4]
            if stall_a0:
                for _ in range(3):
                    await _go_edge(dut)
                    if expect_a0_view is not None:
                        assert int(dut.o_data.value) == expect_a0_view
            if (a0 & 0xFFF0_7FFF) == csrw(CSR_DDATA, 0):
                assert hart_write is not None, f"a0={a0:#x} writes ddata"
                await _go_edge(dut, i_data_we=1, i_data_wdata=hart_write)
                await _go_edge(dut, i_data_we=0)
            elif (a0 & 0xFFFF_F07F) == csrr(0, CSR_DDATA):
                pass
            else:
                raise AssertionError(f"unexpected published a0 word {a0:#x}")
            if a1 == ack_insn:
                await _go_edge(dut, i_data_we=1, i_data_wdata=0)
                await _go_edge(dut, i_data_we=0)
            elif a1 == INSN_NOP:
                pass
            else:
                raise AssertionError(f"unexpected published a1 word {a1:#x}")
            assert a2 == INSN_NOP, f"unexpected published a2 word {a2:#x}"

        # Register reads (write=0) with postexec=1: a0 updates only arg0 and
        # preserves the remaining words, then program-buffer reads and writes
        # see the full capability view.
        for aarsize, after_a0 in (
            (2, (narrow, NO_ASR_META, 1)),
            (3, (ADDR, NO_ASR_META, 1)),
            (4, (ADDR, ROOT_META, 1)),
        ):
            await _set_data(dut, before, NO_ASR_META, 1)
            _, published = await start_cmd(_access(aarsize, write=False, postexec=True))
            await exec_published_a0_a1(
                published,
                hart_write=_pack(ADDR, ROOT_META, 1),
                stall_a0=True,
            )
            await _go_edge(dut)  # one cycle for capability check to settle
            assert int(dut.o_data.value) == _pack(*after_a0), (
                f"aarsize={aarsize} after a0"
            )
            # Program buffer writes a full tagged capability and reads it back.
            await _go_edge(dut, i_data_we=1, i_data_wdata=cap_val)
            await _go_edge(dut, i_data_we=0)
            await _go_edge(dut)  # one cycle for capability check to settle
            assert int(dut.o_data.value) == cap_val, f"aarsize={aarsize} progbuf read"
            await _go_edge(dut, i_parked=1)
            for _ in range(4):
                await _go_edge(dut)
            assert await _cmderr(dut) == 0
            assert await _get_data(dut) == (other, NO_ASR_META, 1), f"aarsize={aarsize}"

        # Register writes (write=1) with postexec=1: a0 reads the narrowed or
        # untagged view; decoded a1 (csrw ddata, x0) releases the view without
        # changing data0..data10; then program-buffer reads and writes see full
        # capabilities.
        for aarsize, a0_view in (
            (3, _pack(ADDR, 0, 0)),
            (4, _pack(ADDR, ROOT_META, 0)),
        ):
            await _set_data(dut, ADDR, ROOT_META, 1)
            seen_a0, published = await start_cmd(
                _access(aarsize, write=True, postexec=True)
            )
            assert seen_a0 == a0_view, f"aarsize={aarsize} a0 view"
            await exec_published_a0_a1(published, stall_a0=True, expect_a0_view=a0_view)
            assert int(dut.o_data.value) == _pack(ADDR, ROOT_META, 1), (
                f"aarsize={aarsize} progbuf read after a1"
            )
            # Program buffer writes a full tagged capability.
            await _go_edge(dut, i_data_we=1, i_data_wdata=cap_val)
            await _go_edge(dut, i_data_we=0)
            await _go_edge(dut)
            assert int(dut.o_data.value) == cap_val, f"aarsize={aarsize} progbuf read2"
            await _go_edge(dut, i_parked=1)
            for _ in range(4):
                await _go_edge(dut)
            assert await _cmderr(dut) == 0
            assert await _get_data(dut) == (other, NO_ASR_META, 1), f"aarsize={aarsize}"

        # Faulting postexec run (i_cmd_err=1): cmderr=3 and idle restores full view.
        await _set_data(dut, ADDR, ROOT_META, 1)
        seen_a0, published = await start_cmd(_access(3, write=True, postexec=True))
        assert seen_a0 == _pack(ADDR, 0, 0)
        await exec_published_a0_a1(published)
        await _go_edge(dut, i_parked=1, i_cmd_err=1)
        await _go_edge(dut, i_cmd_err=1)  # CmdCheck samples sticky i_cmd_err
        for _ in range(3):
            await _go_edge(dut, i_cmd_err=0)
        assert await _cmderr(dut) == 3
        await _write(dut, DM_ABSTRACTCS, 7 << 8)
        assert await _cmderr(dut) == 0
        assert await _get_data(dut) == (ADDR, ROOT_META, 1)
        assert int(dut.o_data.value) == _pack(ADDR, ROOT_META, 1)

        # Core-reset abort before a1 executes: idle restores full view.
        await _set_data(dut, ADDR, ROOT_META, 1)
        await _go_edge(dut, i_slice_all_done=0)
        await _write(dut, DM_COMMAND, _access(3, write=True, postexec=True))
        await _go_edge(dut, i_core_in_reset=1)
        await _go_edge(dut, i_core_in_reset=0)
        await _go_edge(dut)
        assert await _cmderr(dut) == 4
        await _write(dut, DM_ABSTRACTCS, 7 << 8)
        assert int(dut.o_data.value) == _pack(ADDR, ROOT_META, 1)

        # Autoexec via data0 (write=1, aarsize=3, postexec=1).
        await _set_data(dut, ADDR, ROOT_META, 1)
        _, published = await start_cmd(_access(3, write=True, postexec=True))
        await exec_published_a0_a1(published)
        await _go_edge(dut, i_parked=1)
        for _ in range(4):
            await _go_edge(dut)
        assert await _cmderr(dut) == 0
        await _write(dut, DM_ABSTRACTAUTO, 0x1)  # autoexecdata[0]
        seen_a0, published = await start_cmd(
            _access(3, write=True, postexec=True), autoexec_addr=DM_DATA0
        )
        assert seen_a0 == _pack(ADDR, 0, 0)
        await exec_published_a0_a1(published)
        assert int(dut.o_data.value) == _pack(ADDR, ROOT_META, 1)
        await _go_edge(dut, i_data_we=1, i_data_wdata=cap_val)
        await _go_edge(dut, i_data_we=0, i_parked=1)
        for _ in range(4):
            await _go_edge(dut)
        await _write(dut, DM_ABSTRACTAUTO, 0x0)
        assert await _cmderr(dut) == 0
        assert await _get_data(dut) == (other, NO_ASR_META, 1)

        # Autoexec via progbuf0 (write=0, aarsize=3, postexec=1).
        await _set_data(dut, before, NO_ASR_META, 1)
        _, published = await start_cmd(_access(3, write=False, postexec=True))
        await exec_published_a0_a1(published, hart_write=_pack(ADDR, ROOT_META, 1))
        await _go_edge(dut, i_parked=1)
        for _ in range(4):
            await _go_edge(dut)
        assert await _cmderr(dut) == 0
        await _write(dut, DM_ABSTRACTAUTO, 1 << 16)  # autoexecprogbuf[0]
        await _set_data(dut, before, NO_ASR_META, 1)
        _, published = await start_cmd(
            _access(3, write=False, postexec=True),
            autoexec_addr=0x20,
            autoexec_data=INSN_NOP,
        )
        await exec_published_a0_a1(published, hart_write=_pack(ADDR, ROOT_META, 1))
        await _go_edge(dut)
        assert int(dut.o_data.value) == _pack(ADDR, NO_ASR_META, 1)
        await _go_edge(dut, i_data_we=1, i_data_wdata=cap_val)
        await _go_edge(dut, i_data_we=0, i_parked=1)
        for _ in range(4):
            await _go_edge(dut)
        await _write(dut, DM_ABSTRACTAUTO, 0x0)
        assert await _cmderr(dut) == 0
        assert await _get_data(dut) == (other, NO_ASR_META, 1)

        # Autoexec via progbuf0 (write=1, aarsize=4, postexec=1): a1 must
        # publish the ddata acknowledgement so the program buffer reads and
        # stores the tag.
        write4_cmd = _access(4, write=True, postexec=True)
        await _set_data(dut, ADDR, ROOT_META, 1)
        _, published = await start_cmd(write4_cmd)
        await exec_published_a0_a1(published)
        await _go_edge(dut, i_parked=1)
        for _ in range(4):
            await _go_edge(dut)
        assert await _cmderr(dut) == 0
        await _write(dut, DM_ABSTRACTAUTO, 1 << 16)  # autoexecprogbuf[0]
        for init_tag in (1, 0):
            await _set_data(dut, ADDR, ROOT_META, init_tag)
            seen_a0, published = await start_cmd(
                write4_cmd, autoexec_addr=0x20, autoexec_data=INSN_NOP
            )
            assert seen_a0 == _pack(ADDR, ROOT_META, 0)
            await exec_published_a0_a1(published)
            assert int(dut.o_data.value) == _pack(ADDR, ROOT_META, init_tag)
            await _go_edge(dut, i_data_we=1, i_data_wdata=cap_val)
            await _go_edge(dut, i_data_we=0)
            await _go_edge(dut)
            assert int(dut.o_data.value) == cap_val
            await _go_edge(dut, i_parked=1)
            for _ in range(4):
                await _go_edge(dut)
            assert await _cmderr(dut) == 0
            assert await _get_data(dut) == (other, NO_ASR_META, 1)
        await _write(dut, DM_ABSTRACTAUTO, 0x0)

else:

    @cocotb.test()
    async def test_no_rvy_data_registers_above_data1(dut: Any) -> None:
        """Without RVY: datacount 2, nothing at 0x06..0x0e, no capability size."""
        await _setup(dut)
        await _activate_hart(dut)
        assert len(dut.o_data) == 64 and len(dut.i_data_wdata) == 64
        status, abstractcs = await _request(dut, OP_READ, DM_ABSTRACTCS)
        assert status == STATUS_OK and abstractcs & 0xF == 2, (
            f"abstractcs {abstractcs:#x}"
        )
        for reg in range(DM_DATA2, DM_DATA10 + 1):
            await _write(dut, reg, 0xFFFF_FFFF)
            assert await _request(dut, OP_READ, reg) == (STATUS_OK, 0)
        for aarsize in (4, 7):
            await _refused(dut, _access(aarsize, write=False))
            await _refused(dut, _access(aarsize, write=True))
