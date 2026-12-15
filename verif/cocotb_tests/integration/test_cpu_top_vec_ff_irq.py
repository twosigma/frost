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

"""Checked DDR fault-only-first loads with an interrupt pending at the error."""

from typing import Any

import cocotb
from cocotb_tests.integration.test_cpu_top import System, addi, csr, store, trap_program
from cocotb_tests.vector.test_vec_unit_offhead import enc_vle32, enc_vmv_vx, enc_vse32


@cocotb.test()
async def test_masked_ff_error_before_timer_irq(dut: Any) -> None:
    """Retire the trim before taking MTIP and preserve the entire failing sector."""
    s = System(dut)
    # Place the two 32-byte sectors in different 64-byte cache lines.
    base = 0x80000020
    words = [0x12340000 + i for i in range(16)]
    s.program(words, base)
    s.error_reads.add(base + 32)
    mask = 0xFCAD  # Elements 8 and 9 are masked off. The first failing lane is 10.
    vset = 0xC1187057  # vsetivli zero, 16, e32, m2, tu, mu
    setup = [
        addi(2, 0, 0x608),  # mstatus.VS = Dirty, MIE = 1
        csr(0, 2, 0x300),
        addi(2, 0, 0x80),
        csr(0, 2, 0x304),  # mie.MTIE
        addi(4, 0, 1),
        0x01F21213,  # slli x4, x4, 31
        addi(4, 4, 32),
        vset,
        addi(3, 0, mask - 0x10000),
        enc_vmv_vx(0, 3),
        addi(3, 0, -1),
        enc_vmv_vx(8, 3),
    ]
    vle32ff = (enc_vle32(8, 4) & ~(1 << 25)) | (16 << 20)  # v8, (x4), v0.t
    # A dependent csrr vl keeps the successor from retiring during the
    # registered commit of the load, so the trap must save exactly pc + 4.
    pc = trap_program(s, [*setup, vle32ff, csr(6, 0, 0xC20, 2)]) + 4 * len(setup)
    # Report the trap state before restoring the original VL for readback.
    s.program(
        [
            csr(7, 0, 0x342, 2),  # mcause
            csr(8, 0, 0x341, 2),  # mepc
            csr(9, 0, 0xC20, 2),  # vl
            csr(10, 0, 0x008, 2),  # vstart
            store(7, 1, 0x10, 3),
            store(8, 1, 0x18, 3),
            store(9, 1, 0x20, 3),
            store(10, 1, 0x28, 3),
            vset,
            0x000022B7,  # lui x5, 2 (uncached Normal memory)
            enc_vse32(8, 5),
            store(7, 1, 0x30, 3),
            0x0000006F,
        ],
        s.boot + 0x100,
    )
    await s.reset()
    cpu = dut.hart.cpu_inst
    unit = cpu.gen_vector_unit.u_vec_unit
    head = unit.u_head_mmu
    groups: list[tuple[int, int]] = []
    events: list[str] = []

    def observe() -> None:
        if int(head.o_desc_valid.value):
            assert int(head.o_desc_run_sector.value)
            groups.append(
                (int(head.o_desc_first_elem.value), int(head.o_desc_last_elem.value))
            )
        if (
            int(dut.i_axi_rvalid.value)
            and int(dut.i_axi_rresp.value)
            and int(dut.o_axi_rready.value)
        ):
            assert int(cpu.trap_unit_inst.m_int_pending.value)
            assert int(cpu.vec_head_shield.value)
            events.append("SLVERR")
        if int(unit.i_lc_resp_valid.value):
            assert int(cpu.vec_head_shield.value)
            events.append("error" if int(unit.i_lc_resp_error.value) else "good")
        if int(unit.vmu_xw_en.value):
            assert int(unit.vmu_xw_addr.value) == 8  # No write to v9, even transiently.
            events.append("write")
        if int(cpu.vec_vl_trim_valid.value):
            assert int(cpu.vec_head_shield.value)
            assert int(dut.o_debug_commit_valid.value) == 1
            assert int(dut.o_debug_commit_pc.value) == pc
            assert int(cpu.vec_vl_trim.value) == 10
            events.append("trim")
        if int(cpu.trap_taken.value):
            assert int(cpu.csr_vec_vl.value) == 10
            assert int(cpu.csr_vec_vstart.value) == 0
            events.append("trap")

    s.before_edge = observe
    for _ in range(5000):
        await s.step()
        # The AXI model queues R for at least nine cycles after accepting AR.
        if any(status for _, _, _, status in s.reads):
            assert events == ["good", "write"]
            assert int(cpu.vec_head_shield.value)
            dut.i_interrupts.value = 2  # MTIP
            break
    else:
        raise AssertionError(f"Missing second DDR read, {groups=} {events=}")

    await s.until_write(0x40000030)
    assert groups == [(0, 7), (10, 15)]
    assert events == ["good", "write", "SLVERR", "error", "trim", "trap"]
    values = {addr: value for _, addr, value in s.effects}
    assert 0x40000008 not in values  # No fall-through into the failure marker.
    assert values[0x40000010] == (1 << 63) | 7
    assert values[0x40000018] == pc + 4
    assert values[0x40000020] == 10
    assert values[0x40000028] == 0
    assert [values[0x2000 + 4 * i] for i in range(16)] == [
        word if i < 8 and mask & (1 << i) else 0xFFFFFFFF
        for i, word in enumerate(words)
    ]
