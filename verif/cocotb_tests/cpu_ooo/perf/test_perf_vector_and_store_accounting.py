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

"""Check profiling around a cold vector translation and a cached store."""

from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from cocotb_tests import test_real_program as program
from cocotb_tests.bram_programmer import program_bram_image
from encoders.instruction_encode import (
    enc_csrrs,
    enc_csrrw,
    enc_csrrwi,
    enc_fence,
    enc_i,
    enc_i_load,
    enc_j,
    enc_lui,
    enc_mret,
    enc_r,
    enc_s,
)

DDR_BASE = 0x8000_0000
WRAPPER_BASE = 42
CYCLE_LIMIT = 3000
STORE_VALUE = 0x55
STORE_PROGRAM = (
    enc_i(1, 0, 0, 5),
    enc_i(31, 5, 1, 5),  # slli x5, x5, 31 (DDR base)
    enc_i(STORE_VALUE, 0, 0, 6),
    enc_s(6, 5, 3, 0),  # sd x6, (x5)
    enc_fence(),
    enc_i_load(0, 5, 3, 7),  # ld x7, (x5)
)


async def _boot(
    dut: Any, words: tuple[int, ...], ddr_words: tuple[tuple[int, int], ...] = ()
) -> Any:
    """Load instructions through the BRAM port and seed DDR data during reset."""
    await program.prepare_program_start(dut)
    platform = dut.cpu_and_memory_subsystem

    def load_ddr(_: Any) -> None:
        if ddr_words:
            memory = platform.soc.gen_behavioral_ddr.ddr_model.memory
            for address, word in ddr_words:
                memory[(address - DDR_BASE) // 4].value = Immediate(word)

    program.start_clocks((dut.i_clk,), program.CLK_PERIOD_NS * 1000)
    program.start_cpu_clock(dut)
    cocotb.start_soon(program.generate_divided_clock(dut, image_loader=load_ddr))
    program.hold_nic_without_mac_clocks(dut, (platform.soc.nic_access_q,))
    dut.i_uart_rx.value = 1
    dut.i_external_interrupt.value = 0
    for _ in range(program.RESET_CYCLES):
        await RisingEdge(dut.i_clk)
    await program.wait_for_power_on_reset(dut)
    await program_bram_image(dut, [(4 * i, word) for i, word in enumerate(words)])
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1
    return platform.cpu.hart.cpu_inst


async def _sample(dut: Any) -> None:
    """Read the inputs to the next rising edge after they have settled."""
    await FallingEdge(program.cpu_clock(dut))
    await ReadOnly()


def _retired_value(cpu: Any, pc: int) -> int | None:
    if int(cpu.dbg_commit_valid.value) and int(cpu.dbg_commit_pc.value) == pc:
        return int(cpu.dbg_commit_value.value)
    if int(cpu.dbg_commit_2_valid.value) and int(cpu.dbg_commit_2_pc.value) == pc:
        return int(cpu.dbg_commit_2_value.value)
    return None


def _totals(perf: Any, indices: range | tuple[int, ...]) -> tuple[int, ...]:
    """Include the increment latched at the preceding edge in each total."""
    return tuple(
        int(perf.perf_live[index - WRAPPER_BASE].value)
        + int(perf.perf_inc_q[index - WRAPPER_BASE].value)
        for index in indices
    )


def _deltas(before: tuple[int, ...], after: tuple[int, ...]) -> tuple[int, ...]:
    return tuple(end - start for start, end in zip(before, after, strict=True))


@cocotb.test()
async def test_vector_load_head_wait_during_page_walk(dut: Any) -> None:
    """A vector load waiting at the ROB head adds to 42 without a class event."""
    root = DDR_BASE + 0x1000
    supervisor_pc = 0x30
    load_pc = supervisor_pc + 12
    data = 0x1234_5678
    words = (
        enc_i(1, 0, 0, 5),
        enc_i(63, 5, 1, 5),  # satp.MODE = Sv39
        enc_lui(6, root >> 24),
        enc_i(1, 6, 0, 6),  # root PPN = 0x80001
        enc_r(0, 6, 5, 6, 5),  # or x5, x5, x6
        enc_csrrw(0, 0x180, 5),  # satp
        enc_i(0x500, 0, 0, 5),
        enc_i(1, 5, 1, 5),  # mstatus.MPP = S, VS = Initial
        enc_csrrw(0, 0x300, 5),
        enc_i(supervisor_pc, 0, 0, 5),
        enc_csrrw(0, 0x341, 5),  # mepc
        enc_mret(),
        enc_i(1, 0, 0, 6),
        enc_i(34, 6, 1, 6),  # vector VA 16 GiB (root index 16)
        0xCD00_F057,  # vsetivli x0, 1, e32, m1, ta, ma
        0x0203_6407,  # vle32.v v8, (x6)
        0x4280_2557,  # vmv.x.s a0, v8
        enc_j(0, 0),
    )
    vector_pte = root + 16 * 8
    # The two 1 GiB leaves sit in separate lines, so the instruction fetch
    # leaves the vector PTE cold in the cache hierarchy.
    cpu = await _boot(
        dut,
        words,
        (
            (root, 0x4B),  # V/R/X/A for supervisor code
            (root + 4, 0),
            (vector_pte, (DDR_BASE >> 2) | 0xC7),  # V/R/W/A/D for supervisor data
            (vector_pte + 4, 0),
            (DDR_BASE, data),
        ),
    )
    rob = cpu.u_tomasulo.u_rob
    csr = cpu.csr_file_inst
    ptw = cpu.u_ptw
    perf = cpu.u_tomasulo.gen_perf_counters.tomasulo_perf_counters_inst
    indices = range(42, 50)
    before = after = None
    waiting = 0
    for _ in range(CYCLE_LIMIT):
        await _sample(dut)
        if (
            before is None
            and int(cpu.walk_owner_vec_q.value)
            and int(ptw.o_line_req_valid.value)
            and int(ptw.i_line_req_ready.value)
            and int(ptw.o_line_req_addr.value) == vector_pte
        ):
            before = _totals(perf, indices)
            assert int(csr.o_priv.value) == 1 and int(csr.o_vec_vl.value) == 1
        if before is not None and after is None:
            if int(ptw.i_line_resp_valid.value):
                after = _totals(perf, indices)
            else:
                assert int(rob.o_head_valid.value) and int(rob.head_pc.value) == load_pc
                assert not int(rob.o_head_done.value) and not int(rob.i_flush_all.value)
                waiting += 1
        value = _retired_value(cpu, load_pc + 4)
        if value is not None:
            assert value == data, f"vector load returned {value:#x}"
            break
    else:
        raise TimeoutError("translated vector load did not write back")

    assert before is not None and after is not None and waiting >= 8
    delta = _deltas(before, after)
    dut._log.info("Vector PTE read took %d cycles (events 42–49 %s)", waiting, delta)
    assert delta == (waiting, 0, 0, 0, 0, 0, 0, 0)


@cocotb.test()
async def test_committed_store_pending_after_sq_release(dut: Any) -> None:
    """Event 64 counts the cached store's downstream drain while the SQ is empty."""
    cpu = await _boot(dut, (*STORE_PROGRAM, enc_j(0, 0)))
    backend = cpu.u_tomasulo
    perf = backend.gen_perf_counters.tomasulo_perf_counters_inst
    indices = (64, 69)
    before = after = None
    buffer_cycles = l1d_only_cycles = 0
    for _ in range(CYCLE_LIMIT):
        await _sample(dut)
        if after is None:
            in_buffer = int(backend.wbuf_count.value) != 0
            l1d_pending = int(backend.i_coherent_store_pending.value) != 0
            if int(backend.u_sq.o_empty.value) and (in_buffer or l1d_pending):
                if before is None:
                    before = _totals(perf, indices)
                buffer_cycles += in_buffer
                l1d_only_cycles += not in_buffer
            elif before is not None:
                after = _totals(perf, indices)
        value = _retired_value(cpu, 4 * (len(STORE_PROGRAM) - 1))
        if value is not None:
            assert value == STORE_VALUE
            break
    else:
        raise TimeoutError("store, fence and readback did not finish")

    assert before is not None and after is not None
    assert buffer_cycles > 0 and l1d_only_cycles >= 8
    delta = _deltas(before, after)
    dut._log.info(
        "Empty SQ with %d cycles in the write buffer and %d in L1D only (events 64, 69 %s)",
        buffer_cycles,
        l1d_only_cycles,
        delta,
    )
    assert delta == (buffer_cycles + l1d_only_cycles, 0)


@cocotb.test()
async def test_write_buffer_snapshot_and_hpm_selection(dut: Any) -> None:
    """Snapshots 74 and 75 count the store, and HPM selector 0x14b reads zero."""
    snapshot = enc_csrrwi(0, 0x7C1, 1)  # mperfctl
    selector = 0x14B
    words = (
        snapshot,
        *STORE_PROGRAM,
        snapshot,
        enc_i(selector, 0, 0, 5),
        enc_csrrw(0, 0x323, 5),  # mhpmevent3 = WBUF_DRAIN_WRITE
        enc_csrrs(8, 0x323, 0),  # mhpmevent3 readback
        enc_j(0, 0),
    )
    cpu = await _boot(dut, words)
    backend = cpu.u_tomasulo
    perf = backend.gen_perf_counters.tomasulo_perf_counters_inst
    load_pc = 4 * len(STORE_PROGRAM)
    store_pc = load_pc - 8  # sd, fence, ld
    readback_pc = 4 * (len(words) - 2)

    def write_buffer_snapshot() -> tuple[int, ...]:
        return tuple(int(perf.perf_snapshot[i - WRAPPER_BASE].value) for i in (74, 75))

    before = None
    loaded_value = None
    buffer_occupancy = 0
    for _ in range(CYCLE_LIMIT):
        await _sample(dut)
        count = int(backend.wbuf_count.value)
        buffer_occupancy += count
        if _retired_value(cpu, store_pc) is not None:
            assert count == 0
            before = write_buffer_snapshot()
        value = _retired_value(cpu, load_pc)
        if value is not None:
            loaded_value = value
        readback = _retired_value(cpu, readback_pc)
        if readback is not None:
            break
    else:
        raise TimeoutError("store and PMU reads did not retire")

    assert before is not None and before == (0, 0)
    assert loaded_value == STORE_VALUE
    assert int(backend.wbuf_count.value) == 0
    occupancy, drains = _deltas(before, write_buffer_snapshot())
    dut._log.info(
        "Single cached store gave snapshot deltas 74=%d and 75=%d (mhpmevent3 wrote %#x and read %#x)",
        occupancy,
        drains,
        selector,
        readback,
    )
    assert occupancy == buffer_occupancy > 0 and drains == 1
    assert readback == 0
