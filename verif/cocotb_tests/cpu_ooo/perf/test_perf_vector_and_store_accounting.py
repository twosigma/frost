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

"""Check profiling around a cold vector translation and cached stores."""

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
STORE_SETUP = (
    enc_i(1, 0, 0, 5),
    enc_i(31, 5, 1, 5),  # slli x5, x5, 31 (DDR base)
    enc_i(STORE_VALUE, 0, 0, 6),
)
STORE_PROGRAM = (
    *STORE_SETUP,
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
    """Read occupancy and drain snapshots through CSRs and check HPM selection."""
    snapshot = [enc_csrrwi(0, 0x7C1, 1)]  # mperfctl
    low_half_offsets = []
    for event in (74, 75):
        snapshot.extend(
            (
                enc_i(event, 0, 0, 8),
                enc_csrrw(0, 0x7C0, 8),  # mperfsel
                enc_csrrs(9, 0xFC0, 0),  # mperfdata
                enc_csrrs(10, 0xFC1, 0),  # mperfdatah
            )
        )
        # CSR results write back after the ROB's commit sample. Observe the
        # results through dependent instructions, including for mhpmevent3.
        low_half_offsets.append(4 * len(snapshot))
        snapshot.extend((enc_i(0, 9, 0, 11), enc_i(0, 10, 0, 12)))

    # A burst of stores to separate cache lines gives the buffer distinct entries.
    offsets = (0, 64, 128, 192)
    stores = (
        *STORE_SETUP,
        *(enc_s(6, 5, 3, offset) for offset in offsets),
        enc_fence(),
    )
    loads = tuple(enc_i_load(offset, 5, 3, 7) for offset in offsets)
    selector = 0x14B
    words = (
        *snapshot,
        *stores,
        *snapshot,
        *loads,
        enc_i(selector, 0, 0, 5),
        enc_csrrw(0, 0x323, 5),  # mhpmevent3 = WBUF_DRAIN_WRITE
        enc_csrrs(8, 0x323, 0),  # mhpmevent3 readback
        enc_i(0, 8, 0, 11),
        enc_j(0, 0),
    )
    cpu = await _boot(dut, words)
    backend = cpu.u_tomasulo
    end_snapshot_pc = 4 * (len(snapshot) + len(stores))
    first_load_pc = end_snapshot_pc + 4 * len(snapshot)
    load_pcs = range(first_load_pc, first_load_pc + 4 * len(loads), 4)
    readback_pc = 4 * (len(words) - 2)
    csr_pcs = tuple(
        base + offset + half_offset
        for base in (0, end_snapshot_pc)
        for offset in low_half_offsets
        for half_offset in (0, 4)
    )
    checked_pcs = (*csr_pcs, *load_pcs, readback_pc)

    retired = {}
    counts = []
    for _ in range(CYCLE_LIMIT):
        await _sample(dut)
        # The snapshots bracket the only stores. The fence drains them before the second capture.
        counts.append(int(backend.wbuf_count.value))
        for pc in checked_pcs:
            value = _retired_value(cpu, pc)
            if value is not None:
                retired[pc] = value
        if readback_pc in retired:
            break
    else:
        raise TimeoutError("store and PMU reads did not retire")

    def read_counter(low_pc: int) -> int:
        return (retired[low_pc + 4] << 32) | retired[low_pc]

    before = tuple(read_counter(offset) for offset in low_half_offsets)
    after = tuple(read_counter(end_snapshot_pc + offset) for offset in low_half_offsets)
    occupancy, drains = _deltas(before, after)
    peak = max(counts)
    expected_occupancy = sum(counts)
    readback = retired[readback_pc]
    dut._log.info(
        "Write buffer peaked at %d entries (CSR deltas 74=%d and 75=%d, "
        "sampled occupancy %d, mhpmevent3 wrote %#x and read %#x)",
        peak,
        occupancy,
        drains,
        expected_occupancy,
        selector,
        readback,
    )
    assert before == (0, 0)
    assert tuple(retired[pc] for pc in load_pcs) == (STORE_VALUE,) * len(offsets)
    assert counts[-1] == 0
    assert peak > 1, "the write buffer never held multiple entries"
    assert occupancy == expected_occupancy
    assert drains == len(offsets)
    assert readback == 0
