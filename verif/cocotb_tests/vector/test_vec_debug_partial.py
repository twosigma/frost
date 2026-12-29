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

"""Debug Mode partial loads, mid-run halts with vstart, and vector single-stepping."""

from typing import Any

import cocotb
from cocotb.utils import get_sim_time

from cocotb_tests.debug.jtag_dtm import (
    CMDERR_EXCEPTION,
    CSR_DCSR,
    CSR_DPC,
    CSR_MEPC,
    CSR_MSTATUS,
    CSR_MTVEC,
    DCSR_CAUSE_EBREAK,
    DCSR_CAUSE_HALTREQ,
    DCSR_CAUSE_MASK,
    DCSR_CAUSE_SHIFT,
    DCSR_CAUSE_STEP,
    DCSR_EBREAKM,
    DCSR_PRV_MASK,
    DCSR_STEP,
    DM_DMCONTROL,
    DMCONTROL_DMACTIVE,
    DMCONTROL_HALTREQ,
    DMCONTROL_RESUMEREQ,
    DMSTATUS_ALLHALTED,
    INSN_EBREAK,
    INSN_FENCE,
    INSN_NOP,
    DebugModule,
    Dtm,
    JtagDriver,
    addi,
    csrr,
    csrw,
    load,
    store,
)
from cocotb_tests.debug.test_debug import (
    CSR_MCAUSE,
    CSR_MEDELEG,
    CSR_MIDELEG,
    CSR_MIE,
    CSR_MIP,
    CSR_MTVAL,
    _reset,
)
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    generate_divided_clock,
    start_clocks,
    start_cpu_clock,
    takes_last_edge,
)


# The partial load writes v8 before its page fault, which re-parks the hart in
# Debug Mode without an M/S trap. The head unit reports the register write
# itself, so mstatus.VS must read Dirty afterwards.
@cocotb.test()
@takes_last_edge
async def test_partial_load_dirties_vs(dut: Any) -> None:
    """A valid first page writes v8 before an invalid second page re-parks."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=4)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=1), cocotb.log)
    await dm.activate()
    await dm.halt()
    root, l1, l0, frame, dump = (
        0x83500000,
        0x83501000,
        0x83502000,
        0x83503000,
        0x83504000,
    )
    for address, value in (
        (root, ((l1 >> 12) << 10) | 1),
        (l1 + 16, ((l0 >> 12) << 10) | 1),
        (l0, ((frame >> 12) << 10) | 0xC7),
        (l0 + 8, 0),
        (frame + 4088, 0x8877665544332211),
        (dump, 0),
        (dump + 8, 0),
    ):
        await dm.write_mem(address, 8, value)
    await dm.write_csr(0x300, (await dm.read_csr(0x300)) | (3 << 9))
    # vsetivli x0,4,e32,m1,tu,mu; vle32.v v8,(s0)
    await dm.exec_progbuf([0xC1027057])
    await dm.write_gpr(dm.S0, dump)
    vle32 = (1 << 25) | (dm.S0 << 15) | (6 << 12) | (8 << 7) | 0x07
    await dm.exec_progbuf([vle32])
    await dm.write_csr(0x180, (8 << 60) | (root >> 12))
    await dm.exec_progbuf([0x12000073])  # sfence.vma
    await dm.write_gpr(dm.S0, 0x00400FF8)
    saved = await dm.read_csr(0x300)
    clean = (saved & ~((3 << 11) | (3 << 9))) | (1 << 11) | (1 << 17) | (2 << 9)
    await dm.write_csr(0x300, clean)
    await dm.exec_progbuf([vle32], expect=CMDERR_EXCEPTION)
    await dm.clear_cmderr()
    status = await dm.read_csr(0x300)
    vstart = await dm.read_csr(0x008)
    # Record VS before the dump store or any explicit vector CSR write.
    await dm.write_csr(0x300, status & ~(1 << 17))
    await dm.write_csr(0x180, 0)
    await dm.write_gpr(dm.S0, dump)
    vs1r = (1 << 25) | (8 << 20) | (dm.S0 << 15) | (8 << 7) | 0x27
    await dm.exec_progbuf([vs1r])
    low = await dm.read_mem(dump, 8)
    high = await dm.read_mem(dump + 8, 8)
    assert low == 0x8877665544332211 and high == 0, (hex(low), hex(high))
    cocotb.log.info(
        "Debug partial load wrote v8: VS=%d vstart=%d", (status >> 9) & 3, vstart
    )
    assert (status >> 9) & 3 == 3, (
        "partial load changed v8 but left mstatus.VS non-Dirty"
    )

    # A strided load: element 0 at 0x400ff8 is performed at the head, element
    # 1 at 0x401000 faults. VS must read Dirty again.
    await dm.write_mem(frame + 4088, 8, 0x0123456789ABCDEF)
    await dm.write_csr(0x180, (8 << 60) | (root >> 12))
    await dm.exec_progbuf([0x12000073])  # sfence.vma
    await dm.write_gpr(dm.S0, 0x00400FF8)
    await dm.write_gpr(dm.S1, 8)
    saved = await dm.read_csr(0x300)
    clean = (saved & ~((3 << 11) | (3 << 9))) | (1 << 11) | (1 << 17) | (2 << 9)
    await dm.write_csr(0x300, clean)
    # vlse32.v v8, (s0), s1
    vlse32 = (
        (2 << 26)
        | (1 << 25)
        | (dm.S1 << 20)
        | (dm.S0 << 15)
        | (6 << 12)
        | (8 << 7)
        | 0x07
    )
    await dm.exec_progbuf([vlse32], expect=CMDERR_EXCEPTION)
    await dm.clear_cmderr()
    status = await dm.read_csr(0x300)
    await dm.write_csr(0x300, status & ~(1 << 17))
    await dm.write_csr(0x180, 0)
    await dm.write_gpr(dm.S0, dump)
    await dm.exec_progbuf([vs1r])
    low = await dm.read_mem(dump, 8)
    high = await dm.read_mem(dump + 8, 8)
    # Element 0 is the frame's word; element 1 keeps the earlier load's value.
    assert low == 0x8877665589ABCDEF and high == 0, (hex(low), hex(high))
    cocotb.log.info("Debug strided partial load: VS=%d", (status >> 9) & 3)
    assert (status >> 9) & 3 == 3, (
        "strided partial load changed v8 but left VS non-Dirty"
    )


def _enc_bne(rs1: int, rs2: int, offset: int) -> int:
    imm = offset & 0x1FFE
    return (
        (((imm >> 12) & 1) << 31)
        | (((imm >> 5) & 0x3F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (1 << 12)
        | (((imm >> 1) & 0xF) << 8)
        | (((imm >> 11) & 1) << 7)
        | 0x63
    )


def _enc_cbo_flush(rs1: int) -> int:
    return (2 << 20) | (rs1 << 15) | (2 << 12) | 0x0F


def _data_byte(seed: int, elem: int, field: int) -> int:
    """Byte the init helper writes for one field of element ``elem``."""
    return (seed + elem + (0x40 if field else 0)) & 0xFF


def _enc_vmem(
    store_op: bool,
    nf: int,
    mop: int,
    vm: int,
    rs2_or_umop: int,
    rs1: int,
    width: int,
    vd: int,
) -> int:
    return (
        ((nf - 1) << 29)
        | (mop << 26)
        | (vm << 25)
        | ((rs2_or_umop & 0x1F) << 20)
        | (rs1 << 15)
        | (width << 12)
        | (vd << 7)
        | (0x27 if store_op else 0x07)
    )


@cocotb.test()
@takes_last_edge
async def test_step_vector_page_fault_and_restart(dut: Any) -> None:
    """Step a partial S-mode load through MRET with an enabled SSIP pending."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=2)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=0), cocotb.log)
    await dm.activate()
    await dm.halt()

    root, l1, l0 = 0x8350_0000, 0x8350_1000, 0x8350_2000
    first, second, dump = 0x8350_3000, 0x8350_4000, 0x8350_5000
    code, handler = 0x8350_6000, 0x8350_6100
    prefix, suffix = 0x3322_1100_7766_5544, 0x89AB_CDEF_0123_4567
    vle32 = _enc_vmem(False, 1, 0, 1, 0, dm.S0, 6, 8)
    # Sv39 maps the code gigapage directly. The load starts eight bytes
    # before the end of the only mapped data page at VA 0x0040_0000.
    for addr, value in (
        (root, (l1 >> 2) | 1),
        (root + 16, (0x8000_0000 >> 2) | 0xCF),
        (l1 + 16, (l0 >> 2) | 1),
        (l0, (first >> 2) | 0xC7),
        (l0 + 8, 0),
        (first + 4088, prefix),
        (second, suffix),
        (code, vle32 | (addi(7, 7, 1) << 32)),
        (handler, 0x3020_0073 | (INSN_EBREAK << 32)),  # MRET, SSIP vector
    ):
        await dm.write_mem(addr, 8, value, fence=False)
    await dm.fence_i()
    await dm.write_csr(0x180, (8 << 60) | (root >> 12))
    await dm.exec_progbuf([0x1200_0073])  # sfence.vma
    await dm.write_csr(CSR_MTVEC, handler | 1)
    await dm.write_csr(CSR_MEDELEG, 0)
    await dm.write_csr(CSR_MIDELEG, 0)
    await dm.write_csr(CSR_MSTATUS, 3 << 9)
    await dm.exec_progbuf([0xC102_7057])  # vsetivli x0,4,e32,m1,tu,mu
    await dm.write_csr(CSR_MSTATUS, (2 << 9) | 8)  # VS Clean, MIE
    await dm.write_gpr(7, 0)
    await dm.write_gpr(dm.S0, 0x0040_0FF8)
    await dm.write_dpc(code)
    await dm.write_dcsr(DCSR_STEP | DCSR_EBREAKM | 1)
    ssip = 1 << 1
    await dm.write_csr(CSR_MIE, ssip)
    await dm.write_csr(CSR_MIP, ssip)

    async def step_to(pc: int, prv: int, vstart: int) -> None:
        await dm.resume(wait_halted=True)
        await dm.exec_progbuf([csrr(10, CSR_DPC), csrr(11, CSR_DCSR), csrr(12, 0x008)])
        dpc, dcsr, start = [await dm.read_gpr(reg) for reg in (10, 11, 12)]
        detail = (hex(pc), hex(dpc), hex(dcsr), start)
        assert dpc == pc and start == vstart, detail
        assert dcsr & DCSR_PRV_MASK == prv and dcsr & DCSR_STEP, detail
        assert (dcsr & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT == DCSR_CAUSE_STEP, detail

    # Debug 0.13.2 §4.4 stops before the first handler instruction.
    # V §17.1 saves the faulting instruction and first unfinished element.
    await step_to(handler, 3, 2)
    trap = (CSR_MCAUSE, CSR_MEPC, CSR_MTVAL)
    assert [await dm.read_csr(reg) for reg in trap] == [13, code, 0x0040_1000]
    status = await dm.read_csr(CSR_MSTATUS)
    assert status & 0x1E88 == 0x0E80, hex(status)  # MPP=S, VS Dirty, MPIE
    assert await dm.read_csr(CSR_MIP) & ssip

    # Repair the translation and poison the completed prefix. No vector
    # instruction may intervene before the restart because it clears vstart.
    await dm.write_mem(l0 + 8, 8, (second >> 2) | 0xC7)
    poison = prefix ^ 0xFFFF_FFFF_FFFF_FFFF
    await dm.write_mem(first + 4088, 8, poison)
    assert await dm.read_mem(first + 4088, 8) == poison
    await dm.exec_progbuf([0x1200_0073])
    await step_to(code, 1, 2)
    await step_to(code + 4, 1, 0)
    await dm.write_gpr(dm.S0, dump)
    await dm.exec_progbuf([_enc_vmem(True, 1, 0, 1, 0, dm.S0, 6, 8)])
    assert await dm.read_mem(dump, 8) == prefix
    assert await dm.read_mem(dump + 8, 8) == suffix

    # With stepping off, the pending interrupt must precede the marker.
    await dm.set_step(False)
    await dm.resume(wait_halted=True)
    assert await dm.read_dpc() == handler + 4
    dcsr = await dm.read_dcsr()
    assert (dcsr & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT == DCSR_CAUSE_EBREAK
    assert [await dm.read_csr(reg) for reg in trap] == [(1 << 63) | 1, code + 4, 0]
    assert await dm.read_gpr(7) == 0


@cocotb.test()
@takes_last_edge
async def test_mid_run_halt_sets_vstart_and_resumes(dut: Any) -> None:
    """Debug haltreq stops strided, indexed, segment and FoF runs at an element boundary."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    # Resume and haltreq are two DMI scans apart. Use two clocks per TCK so
    # that haltreq arrives while a fast fault-only-first load is still running.
    jtag = JtagDriver(dut, half_period=1)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=0), cocotb.log)
    await dm.activate()
    await dm.halt()

    # Scratch GPRs disjoint from S0/S1/a0..a5/t0/t1 for low-overhead progbuf ops.
    t2, t3, t4, t5, t6 = 7, 28, 29, 30, 31

    async def fast_rd_csr(csr: int) -> int:
        await dm.exec_progbuf([csrr(t2, csr)])
        return await dm.read_gpr(t2)

    async def fast_wr_csr(csr: int, val: int) -> None:
        await dm.write_gpr(t2, val)
        await dm.exec_progbuf([csrw(csr, t2)])

    async def fast_rd_m(addr: int, size: int) -> int:
        await dm.write_gpr(t2, addr)
        await dm.exec_progbuf([load(t3, t2, size, unsigned=True)])
        return await dm.read_gpr(t3)

    async def fast_wr_m(addr: int, size: int, val: int) -> None:
        await dm.write_gpr(t2, addr)
        await dm.write_gpr(t3, val)
        await dm.exec_progbuf([store(t3, t2, size)])

    async def fast_wr_w(addr: int, val: int) -> None:
        await fast_wr_m(addr, 4, val)

    # Enable ebreak -> Debug Mode in M-mode and enable VS.
    dcsr = await fast_rd_csr(CSR_DCSR)
    await fast_wr_csr(CSR_DCSR, dcsr | DCSR_EBREAKM)
    await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) | (3 << 9))
    vlenb = await fast_rd_csr(0xC22)
    assert vlenb == 32, f"expected VLEN=256 (vlenb=32), got {vlenb}"

    # Memory layout in cached DDR (well away from debug_target).
    code_pc = 0x8350_5000
    init_pc = 0x8350_5100
    idx_pc = 0x8350_5200
    src_base = 0x8351_0000
    dst_base = 0x8352_0000
    vrf_buf = 0x8353_0000
    dump_buf = 0x8353_0400
    idx_buf = 0x8353_0800
    root, l1, l0, frame = 0x8354_0000, 0x8354_1000, 0x8354_2000, 0x8354_3000
    va_base = 0x0040_0000
    # The page above the frame is reserved: the fault-only-first cases end their
    # data on the frame's last byte, so nothing may be written at frame + 4096.
    # The first 64 bytes hold a sentinel that check_guard compares after each
    # case initializes its memory.
    guard = frame + 4096
    guard_bytes = 64
    guard_word = 0x5AA5_C33C_F00D_1BAD

    # Sv39 page table: page 0 (va_base) mapped to frame, page 1 unmapped (for FoF trim).
    for addr, val in (
        (root, ((l1 >> 12) << 10) | 1),
        (l1 + 16, ((l0 >> 12) << 10) | 1),
        (l0, ((frame >> 12) << 10) | 0xC7),
        (l0 + 8, 0),
    ):
        await dm.write_mem(addr, 8, val)
    for offset in range(0, guard_bytes, 8):
        await dm.write_mem(guard + offset, 8, guard_word)

    # Native helper at init_pc: fills a2 elements at a0 (stride a1) with bytes
    # f0 = (a3 + i) & 0xff and (if a5 != 0) f1 = (a3 + i + 0x40) & 0xff,
    # optionally cbo.flush-ing each element when a4 != 0. Ends with fence + ebreak.
    # Registers: a0=ptr, a1=stride, a2=count, a3=val, a4=flush, a5=nf2, t0=tmp.
    a0, a1, a2, a3, a4, a5, t0 = 10, 11, 12, 13, 14, 15, 5
    init_prog = [
        store(a3, a0, 1, 0),  # 0: sb a3, 0(a0)
        # beq a5, zero, +12 (skip f1 store)
        ((0 << 31) | (0 << 25) | (0 << 20) | (a5 << 15) | (0 << 12) | (6 << 8) | 0x63),
        addi(t0, a3, 0x40),  # 8: addi t0, a3, 0x40
        store(t0, a0, 1, 1),  # 12: sb t0, 1(a0)
        # beq a4, zero, +8 (skip cbo.flush)
        ((0 << 31) | (0 << 25) | (0 << 20) | (a4 << 15) | (0 << 12) | (4 << 8) | 0x63),
        _enc_cbo_flush(a0),  # 20: cbo.flush (a0)
        # add a0, a0, a1
        (0 << 25) | (a1 << 20) | (a0 << 15) | (0 << 12) | (a0 << 7) | 0x33,
        addi(a3, a3, 1),  # 28: addi a3, a3, 1
        addi(a2, a2, -1),  # 32: addi a2, a2, -1
        _enc_bne(a2, 0, -36),  # 36: bne a2, zero, loop (pc-36 -> 0)
        INSN_FENCE,  # 40: fence
        INSN_EBREAK,  # 44: ebreak
    ]
    for i, word in enumerate(init_prog):
        await dm.write_mem(init_pc + 4 * i, 4, word, fence=False)

    # Native index-table builder at idx_pc: writes 128 16-bit offsets (i * 64) to idx_buf.
    idx_prog = [
        store(a3, a0, 2, 0),  # 0: sh a3, 0(a0)
        addi(a0, a0, 2),  # 4: addi a0, a0, 2
        addi(a3, a3, 64),  # 8: addi a3, a3, 64
        addi(a2, a2, -1),  # 12: addi a2, a2, -1
        _enc_bne(a2, 0, -16),  # 16: bne a2, zero, loop
        INSN_FENCE,  # 20: fence
        INSN_EBREAK,  # 24: ebreak
    ]
    for i, word in enumerate(idx_prog):
        await dm.write_mem(idx_pc + 4 * i, 4, word, fence=False)
    await dm.fence_i()

    # Build the 128-entry e16 index buffer once (offsets 0, 64, 128, ..., 127*64)
    # and load v16..v23 once (no case writes v16..v23).
    await dm.write_gpr(a0, idx_buf)
    await dm.write_gpr(a2, 128)
    await dm.write_gpr(a3, 0)
    await fast_wr_csr(CSR_DPC, idx_pc)
    await dm.resume(wait_halted=True)
    assert await fast_rd_csr(CSR_DPC) == idx_pc + 24

    vl8re8_v8 = (7 << 29) | (1 << 25) | (8 << 20) | (dm.S0 << 15) | (8 << 7) | 0x07
    vl8re8_v16 = (7 << 29) | (1 << 25) | (8 << 20) | (dm.S0 << 15) | (16 << 7) | 0x07
    vs8r_v8 = (7 << 29) | (1 << 25) | (8 << 20) | (dm.S0 << 15) | (8 << 7) | 0x27
    # vsetvli t0, zero, e8, m1/m4/m8, tu, mu selects VLMAX at VLEN=256.
    vlmul_by_vl = {32: 0, 128: 2, 256: 3}
    await dm.write_gpr(dm.S0, idx_buf)
    await dm.exec_progbuf([vl8re8_v16])

    # Install fixed wrapper words around code_pc + 4 once.
    await fast_wr_w(code_pc + 0, csrr(5, 0xC00))  # t0 = cycle before
    await fast_wr_w(code_pc + 8, csrr(6, 0xC00))  # t1 = cycle after
    await fast_wr_w(code_pc + 12, INSN_EBREAK)

    async def run_init(
        base: int, stride: int, count: int, seed: int, *, flush: bool, nf2: bool
    ) -> None:
        await dm.write_gpr(a0, base)
        await dm.write_gpr(a1, stride)
        await dm.write_gpr(a2, count)
        await dm.write_gpr(a3, seed)
        await dm.write_gpr(a4, int(flush))
        await dm.write_gpr(a5, int(nf2))
        await fast_wr_csr(CSR_DPC, init_pc)
        # With flush set, an iteration costs up to two DDR accesses, the store
        # miss and the write-back. At long DDR latencies the 240 iterations of
        # fof_trim's flushed memory initialization (its expect_vl) outlast the
        # 400 polls of resume(wait_halted=True), so wait for the ebreak with a
        # larger limit. The 256-element staging initialization runs without
        # flush.
        await dm.resume()
        await dm.wait_status(DMSTATUS_ALLHALTED, timeout=2000)
        assert await fast_rd_csr(CSR_DPC) == init_pc + 44

    async def check_guard(name: str) -> None:
        """Fail if anything wrote into the reserved page above the frame."""
        for offset in range(0, guard_bytes, 8):
            got = await fast_rd_m(guard + offset, 8)
            assert got == guard_word, (
                name,
                "write past frame + 4096",
                hex(guard + offset),
                hex(got),
            )

    async def prepare_case(
        *,
        vl: int,
        mem_elems: int,
        is_store: bool,
        nf: int,
        mem_base: int,
        mem_stride: int,
        seed: int,
        flush: bool,
        init_vrf: bool = True,
    ) -> None:
        # Initialize memory and (when requested) VRF staging buffer natively.
        # Memory covers only the mem_elems elements the instruction can reach: a
        # fault-only-first case keeps the elements from its fault on in the
        # unmapped page, so vl of them would run past the frame. The staging
        # buffer holds all vl elements because the tail checks read them.
        mem_seed = 0x90 if is_store else seed
        reg_seed = seed if is_store else 0xA0
        await run_init(
            mem_base, mem_stride, mem_elems, mem_seed, flush=flush, nf2=(nf == 2)
        )
        if init_vrf:
            await run_init(vrf_buf, 1, vl, reg_seed, flush=False, nf2=False)
            if nf == 2:
                await run_init(
                    vrf_buf + vl,
                    1,
                    vl,
                    (reg_seed + 0x40) & 0xFF,
                    flush=False,
                    nf2=False,
                )
            await fast_wr_csr(0x008, 0)
            await dm.write_gpr(dm.S0, vrf_buf)
            await dm.exec_progbuf([vl8re8_v8])

    # Cached vle8ff.v loads one 32-byte sector per command. Span eight sectors
    # so JTAG haltreq arrives before the trim even at minimum DDR latency.
    # Eight is the most a case can span: at VLEN=256 the longest fault-only-first
    # run is e8, LMUL=8 (vl=256), and a fault inside it leaves at most 255
    # elements, one partial sector and seven full ones. More margin has to come
    # from faster halt delivery, not from a longer span.
    # Measured at the minimum DDR latency, where the run is shortest
    # (FROST_DDR_MODEL_SEED=840 selects it today): the uninterrupted run takes 415
    # cycles, and the halt is seen 192 cycles after the haltreq write, at element
    # 48 of 240. The margin, full - halt_lat = 223, subtracts two separately timed
    # intervals, so read it as headroom, not as the cycles the run still had when
    # the halt took effect. The DEBUG_HALT log line reports it for every case.
    vle8ff_fault_elem = 16 + 7 * 32
    cases = [
        # (name, insn, vl, is_store, nf, phys_base, va_base, stride, seed, flush, indexed, sv39, expect_vl)
        (
            "strided_ld",
            _enc_vmem(False, 1, 2, 1, dm.S1, dm.S0, 0, 8),
            32,
            False,
            1,
            src_base,
            src_base,
            64,
            0x11,
            True,
            False,
            False,
            32,
        ),
        (
            "strided_st",
            _enc_vmem(True, 1, 2, 1, dm.S1, dm.S0, 0, 8),
            32,
            True,
            1,
            dst_base,
            dst_base,
            64,
            0x21,
            True,
            False,
            False,
            32,
        ),
        (
            "indexed_ld",
            _enc_vmem(False, 1, 1, 1, 16, dm.S0, 5, 8),
            32,
            False,
            1,
            src_base,
            src_base,
            64,
            0x31,
            True,
            True,
            False,
            32,
        ),
        (
            "indexed_st",
            _enc_vmem(True, 1, 3, 1, 16, dm.S0, 5, 8),
            32,
            True,
            1,
            dst_base,
            dst_base,
            64,
            0x41,
            True,
            True,
            False,
            32,
        ),
        (
            "seg2_ld",
            _enc_vmem(False, 2, 2, 1, dm.S1, dm.S0, 0, 8),
            32,
            False,
            2,
            src_base,
            src_base,
            64,
            0x51,
            True,
            False,
            False,
            32,
        ),
        (
            "seg2_st",
            _enc_vmem(True, 2, 2, 1, dm.S1, dm.S0, 0, 8),
            32,
            True,
            2,
            dst_base,
            dst_base,
            64,
            0x61,
            True,
            False,
            False,
            32,
        ),
        (
            "fof_trim",
            _enc_vmem(False, 1, 0, 1, 0x10, dm.S0, 0, 8),
            256,
            False,
            1,
            frame + 4096 - vle8ff_fault_elem,
            va_base + 4096 - vle8ff_fault_elem,
            1,
            0x71,
            True,
            False,
            True,
            vle8ff_fault_elem,
        ),
        (
            "fof_seg2_trim",
            _enc_vmem(False, 2, 0, 1, 0x10, dm.S0, 0, 8),
            128,
            False,
            2,
            frame + 4096 - 192,
            va_base + 4096 - 192,
            2,
            0x81,
            True,
            False,
            True,
            96,
        ),
    ]

    for (
        name,
        insn,
        vl,
        is_store,
        nf,
        phys_base,
        eff_base,
        stride,
        seed,
        flush,
        indexed,
        sv39,
        expect_vl,
    ) in cases:
        vset_insn = (vlmul_by_vl[vl] << 20) | (7 << 12) | (5 << 7) | 0x57
        await fast_wr_w(code_pc + 4, insn)
        await dm.fence_i()
        insn_pc = code_pc + 4

        # Step 1: uninterrupted baseline to measure full-instruction cycles.
        await fast_wr_csr(0x180, 0)
        await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) & ~(1 << 17))
        await prepare_case(
            vl=vl,
            mem_elems=expect_vl,
            is_store=is_store,
            nf=nf,
            mem_base=phys_base,
            mem_stride=stride,
            seed=seed,
            flush=flush,
            init_vrf=False,
        )
        if sv39:
            await check_guard(name)
        await fast_wr_csr(0x008, 0)
        await dm.exec_progbuf([vset_insn])
        if sv39:
            await fast_wr_csr(0x180, (8 << 60) | (root >> 12))
            await dm.exec_progbuf([0x12000073])  # sfence.vma
            st_base = await fast_rd_csr(CSR_MSTATUS)
            await fast_wr_csr(
                CSR_MSTATUS, (st_base & ~(3 << 11)) | (1 << 11) | (1 << 17)
            )
        await dm.write_gpr(dm.S0, eff_base)
        await dm.write_gpr(dm.S1, stride)
        await fast_wr_csr(CSR_DPC, code_pc)
        await dm.resume(wait_halted=True)
        assert await fast_rd_csr(CSR_DPC) == code_pc + 12, name
        t_full = (await dm.read_gpr(6)) - (await dm.read_gpr(5))
        assert await fast_rd_csr(0xC20) == expect_vl, name
        assert await fast_rd_csr(0x008) == 0, name

        # Step 2: mid-run debug halt + prestart verification/poison + dret resume.
        await fast_wr_csr(0x180, 0)
        await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) & ~(1 << 17))
        await prepare_case(
            vl=vl,
            mem_elems=expect_vl,
            is_store=is_store,
            nf=nf,
            mem_base=phys_base,
            mem_stride=stride,
            seed=seed,
            flush=flush,
            init_vrf=True,
        )
        if sv39:
            await check_guard(name)
        await dm.exec_progbuf([vset_insn])
        if sv39:
            await fast_wr_csr(0x180, (8 << 60) | (root >> 12))
            await dm.exec_progbuf([0x12000073])  # sfence.vma
        st_pre = await fast_rd_csr(CSR_MSTATUS)
        # Enter the vector instruction with mstatus.VS = Clean (2) to verify
        # mid-run halt dirties VS on both loads and stores.
        st_clean = (st_pre & ~((3 << 9) | (3 << 11) | (1 << 17))) | (2 << 9)
        if sv39:
            st_clean |= (1 << 11) | (1 << 17)
        await fast_wr_csr(CSR_MSTATUS, st_clean)
        await dm.write_gpr(dm.S0, eff_base)
        await dm.write_gpr(dm.S1, stride)
        await fast_wr_csr(CSR_DPC, insn_pc)

        # Resume and immediately assert haltreq over JTAG while the run is in
        # flight; count polls and core cycles until allhalted.
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_RESUMEREQ)
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_HALTREQ)
        t_req = int(get_sim_time("ns"))
        polls = 0
        while True:
            polls += 1
            st = await dm.dmstatus()
            if st & DMSTATUS_ALLHALTED:
                break
            assert polls < 200, f"{name}: timeout waiting for mid-run halt"
        t_halt = int(get_sim_time("ns"))
        await dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE)
        halt_cycles = (t_halt - t_req) // CLK_PERIOD_NS

        # Capture dpc, dcsr, mstatus, vstart, vl in one progbuf execution.
        await dm.exec_progbuf(
            [
                csrr(t2, CSR_DPC),
                csrr(t3, CSR_DCSR),
                csrr(t4, CSR_MSTATUS),
                csrr(t5, 0x008),
                csrr(t6, 0xC20),
            ]
        )
        dpc = await dm.read_gpr(t2)
        dcsr_now = await dm.read_gpr(t3)
        mstatus_halt = await dm.read_gpr(t4)
        vstart_halt = await dm.read_gpr(t5)
        vl_halt = await dm.read_gpr(t6)
        cause = (dcsr_now & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT

        cocotb.log.info(
            "DEBUG_HALT %-14s full=%d halt_lat=%d margin=%d polls=%d vstart=%d/%d "
            "vs=%d dpc=%#x",
            name,
            t_full,
            halt_cycles,
            t_full - halt_cycles,
            polls,
            vstart_halt,
            vl_halt,
            (mstatus_halt >> 9) & 3,
            dpc,
        )
        assert dpc == insn_pc, (name, hex(dpc), hex(insn_pc))
        assert cause == DCSR_CAUSE_HALTREQ, (name, cause)
        timing = (
            f"{name}: halt_lat={halt_cycles} full={t_full} vstart={vstart_halt} "
            f"expect_vl={expect_vl}; the halt must land inside the run (vstart 0 "
            "is before the first element, expect_vl means the run finished first; "
            "see the margin note at vle8ff_fault_elem)"
        )
        assert 0 < vstart_halt < expect_vl, timing
        assert vl_halt == vl, (name, vl_halt, vl)
        assert (mstatus_halt >> 9) & 3 == 3, (
            f"{name}: mid-run halt left mstatus.VS non-Dirty"
        )
        assert halt_cycles < t_full, timing

        # Temporarily clear MPRV so progbuf memory checks use physical DDR.
        if sv39:
            await fast_wr_csr(CSR_MSTATUS, mstatus_halt & ~(1 << 17))
        saved_s0 = await dm.read_gpr(dm.S0)
        poison_elems = sorted({0, vstart_halt - 1})

        def poison_for(elem: int) -> int:
            # Each field is poisoned with the complement of the byte it carries,
            # so a resumed run that moves a prestart element again cannot
            # reproduce the expected byte, whatever the seed or the halt point.
            return sum((_data_byte(seed, elem, f) ^ 0xFF) << (8 * f) for f in range(nf))

        if not is_store:
            # Save v8..v15 with vstart=0, inspect prestart & post-vstart lanes,
            # poison prestart source bytes, then restore vstart.
            await fast_wr_csr(0x008, 0)
            await dm.write_gpr(dm.S0, dump_buf)
            await dm.exec_progbuf([vs8r_v8])
            for elem in poison_elems:
                for f in range(nf):
                    got = await fast_rd_m(dump_buf + f * vl + elem, 1)
                    want = _data_byte(seed, elem, f)
                    assert got == want, (
                        name,
                        "prestart_ld",
                        elem,
                        f,
                        hex(got),
                        hex(want),
                    )
            for elem in sorted({vstart_halt, expect_vl - 1}):
                for f in range(nf):
                    got = await fast_rd_m(dump_buf + f * vl + elem, 1)
                    want = _data_byte(0xA0, elem, f)
                    assert got == want, (
                        name,
                        "unstarted_ld",
                        elem,
                        f,
                        hex(got),
                        hex(want),
                    )
            for elem in poison_elems:
                await fast_wr_m(phys_base + elem * stride, nf, poison_for(elem))
        else:
            for elem in poison_elems:
                got_pair = await fast_rd_m(phys_base + elem * stride, nf)
                for f in range(nf):
                    got = (got_pair >> (8 * f)) & 0xFF
                    want = _data_byte(seed, elem, f)
                    assert got == want, (
                        name,
                        "prestart_st",
                        elem,
                        f,
                        hex(got),
                        hex(want),
                    )
            for elem in sorted({vstart_halt, expect_vl - 1}):
                got_pair = await fast_rd_m(phys_base + elem * stride, nf)
                for f in range(nf):
                    got = (got_pair >> (8 * f)) & 0xFF
                    want = _data_byte(0x90, elem, f)
                    assert got == want, (
                        name,
                        "unstarted_st",
                        elem,
                        f,
                        hex(got),
                        hex(want),
                    )
            for elem in poison_elems:
                await fast_wr_m(phys_base + elem * stride, nf, poison_for(elem))

        await dm.write_gpr(dm.S0, saved_s0)
        await fast_wr_csr(0x008, vstart_halt)
        if sv39:
            await fast_wr_csr(CSR_MSTATUS, mstatus_halt)

        # Resume via dret and wait for ebreak after instruction completes.
        await dm.resume(wait_halted=True)
        await dm.exec_progbuf(
            [csrr(t2, CSR_DPC), csrr(t3, CSR_DCSR), csrr(t4, 0x008), csrr(t5, 0xC20)]
        )
        dpc_after = await dm.read_gpr(t2)
        cause_after = ((await dm.read_gpr(t3)) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
        assert dpc_after == code_pc + 12, (name, hex(dpc_after))
        assert cause_after == DCSR_CAUSE_EBREAK, (name, cause_after)
        assert await dm.read_gpr(t4) == 0, (name, "vstart after dret resume")
        assert await dm.read_gpr(t5) == expect_vl, (name, "vl after dret resume")

        # Verify final architectural state (and prestart non-rewriting).
        if sv39:
            await fast_wr_csr(
                CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) & ~(1 << 17)
            )
            await fast_wr_csr(0x180, 0)
        if not is_store:
            await dm.write_gpr(dm.S0, dump_buf)
            await dm.exec_progbuf([vs8r_v8])
            check_elems = sorted(
                set(poison_elems) | {vstart_halt, expect_vl - 1, min(expect_vl, vl - 1)}
            )
            for elem in check_elems:
                for f in range(nf):
                    got = await fast_rd_m(dump_buf + f * vl + elem, 1)
                    if elem < expect_vl:
                        want = _data_byte(seed, elem, f)
                    else:
                        want = _data_byte(0xA0, elem, f)
                    assert got == want, (name, "final_ld", elem, f, hex(got), hex(want))
        else:
            check_elems = sorted(set(poison_elems) | {vstart_halt, vl - 1})
            for elem in check_elems:
                got_pair = await fast_rd_m(phys_base + elem * stride, nf)
                for f in range(nf):
                    got = (got_pair >> (8 * f)) & 0xFF
                    if elem in poison_elems:
                        # Stores must leave the poison alone: a rewrite restores
                        # the byte the register holds.
                        want = _data_byte(seed, elem, f) ^ 0xFF
                    else:
                        want = _data_byte(seed, elem, f)
                    assert got == want, (name, "final_st", elem, f, hex(got), hex(want))


@cocotb.test()
@takes_last_edge
async def test_single_step_strided_load_and_store(dut: Any) -> None:
    """Step a strided load, store and FP add through the last active element."""
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(generate_divided_clock(dut))
    await _reset(dut)
    jtag = JtagDriver(dut, half_period=2)
    await jtag.reset()
    dm = DebugModule(Dtm(jtag, idle_cycles=0), cocotb.log)
    await dm.activate()
    await dm.halt()

    t2, t3, t4, t5 = 7, 28, 29, 30
    a0, a1, a2, a3, a4 = 10, 11, 12, 13, 14

    async def fast_rd_csr(csr: int) -> int:
        await dm.exec_progbuf([csrr(t2, csr)])
        return await dm.read_gpr(t2)

    async def fast_wr_csr(csr: int, val: int) -> None:
        await dm.write_gpr(t2, val)
        await dm.exec_progbuf([csrw(csr, t2)])

    async def fast_rd_m(addr: int, size: int) -> int:
        await dm.write_gpr(t2, addr)
        await dm.exec_progbuf([load(t3, t2, size, unsigned=True)])
        return await dm.read_gpr(t3)

    async def fast_wr_m(addr: int, size: int, val: int) -> None:
        await dm.write_gpr(t2, addr)
        await dm.write_gpr(t3, val)
        await dm.exec_progbuf([store(t3, t2, size)])

    # Enable ebreak -> Debug Mode in M-mode and enable VS.
    dcsr_base = (await fast_rd_csr(CSR_DCSR)) | DCSR_EBREAKM
    await fast_wr_csr(CSR_DCSR, dcsr_base & ~DCSR_STEP)
    await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) | (3 << 9))

    code_pc = 0x8350_6000
    init_pc = 0x8350_6100
    src_base = 0x8355_0000
    dst_base = 0x8356_0000
    vrf_buf = 0x8357_0000
    dump_buf = 0x8357_0400

    # Native helper at init_pc: stores (a3 + i) & 0xff at a0 + i*a1 for a2 elements,
    # optionally cbo.flush-ing each line when a4 != 0, then fence + ebreak.
    init_prog = [
        store(a3, a0, 1, 0),  # 0: sb a3, 0(a0)
        ((0 << 31) | (0 << 25) | (0 << 20) | (a4 << 15) | (0 << 12) | (4 << 8) | 0x63),
        _enc_cbo_flush(a0),  # 8: cbo.flush (a0)
        (0 << 25) | (a1 << 20) | (a0 << 15) | (0 << 12) | (a0 << 7) | 0x33,
        addi(a3, a3, 1),  # 16: addi a3, a3, 1
        addi(a2, a2, -1),  # 20: addi a2, a2, -1
        _enc_bne(a2, 0, -24),  # 24: bne a2, zero, loop
        INSN_FENCE,  # 28: fence
        INSN_EBREAK,  # 32: ebreak
    ]
    for i, word in enumerate(init_prog):
        await dm.write_mem(init_pc + 4 * i, 4, word, fence=False)
    await dm.fence_i()

    async def run_init(
        base: int, stride: int, count: int, seed: int, *, flush: bool
    ) -> None:
        await fast_wr_csr(CSR_DCSR, dcsr_base & ~DCSR_STEP)
        await dm.write_gpr(a0, base)
        await dm.write_gpr(a1, stride)
        await dm.write_gpr(a2, count)
        await dm.write_gpr(a3, seed)
        await dm.write_gpr(a4, int(flush))
        await fast_wr_csr(CSR_DPC, init_pc)
        await dm.resume(wait_halted=True)
        assert await fast_rd_csr(CSR_DPC) == init_pc + 32

    vl = 16
    stride = 64
    # vsetivli x0, 16, e8, m1, tu, mu -> vl = 16
    vsetivli_16_e8 = (3 << 30) | (0x00 << 20) | (16 << 15) | (7 << 12) | (0 << 7) | 0x57
    vl1re8_v8 = (
        (0 << 29) | (1 << 25) | (8 << 20) | (dm.S0 << 15) | (0 << 12) | (8 << 7) | 0x07
    )
    vs1r_v8 = (
        (0 << 29) | (1 << 25) | (8 << 20) | (dm.S0 << 15) | (0 << 12) | (8 << 7) | 0x27
    )
    vlse8_v8 = _enc_vmem(False, 1, 2, 1, dm.S1, dm.S0, 0, 8)
    vsse8_v8 = _enc_vmem(True, 1, 2, 1, dm.S1, dm.S0, 0, 8)

    async def check_v8_bytes(tag: str, seed: int) -> None:
        await dm.write_gpr(dm.S0, dump_buf)
        await dm.exec_progbuf([vs1r_v8])
        lo = await fast_rd_m(dump_buf, 8)
        hi = await fast_rd_m(dump_buf + 8, 8)
        for elem in range(vl):
            word = lo if elem < 8 else hi
            got = (word >> (8 * (elem & 7))) & 0xFF
            want = (seed + elem) & 0xFF
            assert got == want, (tag, elem, hex(got), hex(want))

    # 1. Single-step over a cold-line strided load (16 elements across 16 cache lines).
    #    Verify the whole load completes before halting, vstart returns to 0, VS becomes
    #    Dirty, and all 16 elements land in v8.
    await run_init(src_base, stride, vl, 0x31, flush=True)
    await run_init(vrf_buf, 1, vl, 0xA0, flush=False)
    await fast_wr_csr(0x008, 0)
    await dm.write_gpr(dm.S0, vrf_buf)
    await dm.exec_progbuf([vsetivli_16_e8, vl1re8_v8])
    assert await fast_rd_csr(0xC20) == vl
    await fast_wr_m(code_pc + 0, 4, vlse8_v8)
    await fast_wr_m(code_pc + 4, 4, INSN_NOP)
    await fast_wr_m(code_pc + 8, 4, INSN_EBREAK)
    await dm.fence_i()

    mstatus_clean = ((await fast_rd_csr(CSR_MSTATUS)) & ~(3 << 9)) | (2 << 9)
    await fast_wr_csr(CSR_MSTATUS, mstatus_clean)
    await dm.write_gpr(dm.S0, src_base)
    await dm.write_gpr(dm.S1, stride)
    await fast_wr_csr(CSR_DPC, code_pc)
    await fast_wr_csr(CSR_DCSR, dcsr_base | DCSR_STEP)
    await dm.resume(wait_halted=True)

    await dm.exec_progbuf(
        [csrr(t2, CSR_DPC), csrr(t3, CSR_DCSR), csrr(t4, 0x008), csrr(t5, CSR_MSTATUS)]
    )
    dpc = await dm.read_gpr(t2)
    cause = ((await dm.read_gpr(t3)) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    vstart_after = await dm.read_gpr(t4)
    vs_after = ((await dm.read_gpr(t5)) >> 9) & 3
    cocotb.log.info(
        "STEP strided_ld dpc=%#x cause=%d vstart=%d vs=%d",
        dpc,
        cause,
        vstart_after,
        vs_after,
    )
    assert dpc == code_pc + 4, (hex(dpc), hex(code_pc + 4))
    assert cause == DCSR_CAUSE_STEP, cause
    assert vstart_after == 0, vstart_after
    assert vs_after == 3, vs_after
    await check_v8_bytes("step_ld", 0x31)

    # 2. Single-step over a cold-line strided store (16 elements across 16 cache lines).
    #    Verify the whole store completes before halting, vstart == 0, and all 16
    #    memory locations receive their stored bytes.
    await run_init(dst_base, stride, vl, 0x90, flush=True)
    await run_init(vrf_buf, 1, vl, 0x51, flush=False)
    await fast_wr_csr(0x008, 0)
    await dm.write_gpr(dm.S0, vrf_buf)
    await dm.exec_progbuf([vsetivli_16_e8, vl1re8_v8])
    assert await fast_rd_csr(0xC20) == vl
    await fast_wr_m(code_pc + 0, 4, vsse8_v8)
    await fast_wr_m(code_pc + 4, 4, INSN_NOP)
    await fast_wr_m(code_pc + 8, 4, INSN_EBREAK)
    await dm.fence_i()

    await dm.write_gpr(dm.S0, dst_base)
    await dm.write_gpr(dm.S1, stride)
    await fast_wr_csr(CSR_DPC, code_pc)
    await fast_wr_csr(CSR_DCSR, dcsr_base | DCSR_STEP)
    await dm.resume(wait_halted=True)

    await dm.exec_progbuf([csrr(t2, CSR_DPC), csrr(t3, CSR_DCSR), csrr(t4, 0x008)])
    dpc = await dm.read_gpr(t2)
    cause = ((await dm.read_gpr(t3)) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    vstart_after = await dm.read_gpr(t4)
    cocotb.log.info(
        "STEP strided_st dpc=%#x cause=%d vstart=%d", dpc, cause, vstart_after
    )
    assert dpc == code_pc + 4, (hex(dpc), hex(code_pc + 4))
    assert cause == DCSR_CAUSE_STEP, cause
    assert vstart_after == 0, vstart_after

    for elem in range(vl):
        got = await fast_rd_m(dst_base + elem * stride, 1)
        want = (0x51 + elem) & 0xFF
        assert got == want, ("step_st", elem, hex(got), hex(want))

    # 3. Single-step over a cold-line strided load with an enabled MTI pending
    #    (dcsr.stepie is hardwired 0): the step masks the interrupt throughout the
    #    run, completes all 16 elements, clears vstart, and halts at code_pc + 4.
    await run_init(src_base, stride, vl, 0x71, flush=True)
    await run_init(vrf_buf, 1, vl, 0xC0, flush=False)
    await fast_wr_csr(0x008, 0)
    await dm.write_gpr(dm.S0, vrf_buf)
    await dm.exec_progbuf([vsetivli_16_e8, vl1re8_v8])
    assert await fast_rd_csr(0xC20) == vl
    await fast_wr_m(code_pc + 0, 4, vlse8_v8)
    await fast_wr_m(code_pc + 4, 4, INSN_NOP)
    await fast_wr_m(code_pc + 8, 4, INSN_EBREAK)
    await dm.fence_i()

    # Arm MTI immediately (mtimecmp = 0, mie.MTIE = 1, mstatus.MIE = 1).
    await fast_wr_m(0x4000_0018, 4, 0)
    await fast_wr_m(0x4000_001C, 4, 0)
    await fast_wr_csr(0x304, 1 << 7)  # mie.MTIE
    await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) | (1 << 3))
    await dm.write_gpr(dm.S0, src_base)
    await dm.write_gpr(dm.S1, stride)
    await fast_wr_csr(CSR_DPC, code_pc)
    await fast_wr_csr(CSR_DCSR, dcsr_base | DCSR_STEP)
    await dm.resume(wait_halted=True)

    await dm.exec_progbuf([csrr(t2, CSR_DPC), csrr(t3, CSR_DCSR), csrr(t4, 0x008)])
    dpc = await dm.read_gpr(t2)
    cause = ((await dm.read_gpr(t3)) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    vstart_after = await dm.read_gpr(t4)
    # Disarm MTI cleanly before reading back v8.
    await fast_wr_m(0x4000_001C, 4, 0xFFFF_FFFF)
    await fast_wr_csr(0x304, 0)
    await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) & ~(1 << 3))
    await fast_wr_csr(CSR_DCSR, dcsr_base & ~DCSR_STEP)

    cocotb.log.info(
        "STEP strided_ld_mti dpc=%#x cause=%d vstart=%d", dpc, cause, vstart_after
    )
    assert dpc == code_pc + 4, (hex(dpc), hex(code_pc + 4))
    assert cause == DCSR_CAUSE_STEP, cause
    assert vstart_after == 0, vstart_after
    await check_v8_bytes("step_ld_mti", 0x71)

    # 4. Cross from v8 to v9 on the last active FP32 element. Only that
    # element signals invalid. Preserve the seeded DZ and all seven tails.
    await fast_wr_csr(CSR_MSTATUS, (await fast_rd_csr(CSR_MSTATUS)) | (3 << 13))
    await fast_wr_csr(0x003, 0x08)  # fcsr, RNE and sticky DZ
    src = [0x3F800000 + (i << 20) for i in range(8)] + [0x7F800001] * 8
    old = [0xBC000000 + i for i in range(16)]
    for addr, image in ((vrf_buf, src), (dst_base, old)):
        for i in range(0, 16, 2):
            await fast_wr_m(addr + 4 * i, 8, image[i] | (image[i + 1] << 32))

    def set_e32_m2(n: int) -> int:
        return (3 << 30) | (0x11 << 20) | (n << 15) | (7 << 12) | 0x57

    await dm.write_gpr(dm.S0, vrf_buf)
    await dm.write_gpr(dm.S1, dst_base)
    await dm.exec_progbuf(
        [
            set_e32_m2(16),
            _enc_vmem(False, 1, 0, 1, 0, dm.S0, 6, 8),
            _enc_vmem(False, 1, 0, 1, 0, dm.S1, 6, 16),
            set_e32_m2(9),
        ]
    )
    assert await fast_rd_csr(0xC20) == 9
    vfadd_vv = (1 << 25) | (8 << 20) | (8 << 15) | (1 << 12) | (16 << 7) | 0x57
    await fast_wr_m(code_pc, 4, vfadd_vv)
    await dm.fence_i()
    await fast_wr_csr(CSR_DPC, code_pc)
    await fast_wr_csr(CSR_DCSR, dcsr_base | DCSR_STEP)
    await dm.resume(wait_halted=True)
    dpc = await fast_rd_csr(CSR_DPC)
    cause = ((await fast_rd_csr(CSR_DCSR)) & DCSR_CAUSE_MASK) >> DCSR_CAUSE_SHIFT
    assert dpc == code_pc + 4, hex(dpc)
    assert cause == DCSR_CAUSE_STEP, cause
    assert await fast_rd_csr(0x008) == 0
    assert await fast_rd_csr(0x003) == 0x18
    await fast_wr_csr(CSR_DCSR, dcsr_base & ~DCSR_STEP)
    await dm.write_gpr(dm.S0, dump_buf)
    await dm.exec_progbuf([set_e32_m2(16), _enc_vmem(True, 1, 0, 1, 0, dm.S0, 6, 16)])
    expected = [v + 0x00800000 for v in src[:8]] + [0x7FC00000] + old[9:]
    for i in range(0, 16, 2):
        got = await fast_rd_m(dump_buf + 4 * i, 8)
        want = expected[i] | (expected[i + 1] << 32)
        assert got == want, ("step_fp", i, hex(got), hex(want))
    cocotb.log.info("STEP vfadd.vv dpc=%#x cause=%d fcsr=0x18", dpc, cause)
