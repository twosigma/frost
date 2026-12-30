#    Copyright (c) 2026 John Goodacre.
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

"""Check vector capability faults beside an interrupt, in Debug Mode and of tiles.

The programs run on the hybrid RVY build in Integer Pointer Mode, where ddc
authorises every data access: a ddc whose bounds end inside a strided access
refuses the elements past them. The directed programs of sw/apps/rvy_directed
compare the forms of the V extension with the reference model. Two cases need an
interrupt at a chosen element and a debug module. The third covers the tile loads
and stores of Zvvm, which the model does not have: it follows the elements a tile
completes, and the memory and tags it leaves, through the whole core.
"""

from typing import Any

import cocotb

from config import RVY_HYBRID
from cocotb_tests.debug.test_debug_vector import (
    CSR_DPC,
    CSR_MSTATUS,
    CSR_VSTART,
    DDR,
    DONE,
    FENCE,
    MMIO,
    PROGBUF,
    SPIN,
    VT_E32_M1,
    VT_E32_M8,
    Bench,
    Code,
    addi,
    check_precise,
    csrr,
    csrw,
    csrwi,
    enc_vlse32,
    li,
    lui,
    pattern,
    store,
    vsetvli,
    words32,
)
from cocotb_tests.integration.test_cpu_top import System, load
from cocotb_tests.vector.test_vec_unit_offhead import enc_vle32, enc_vmv_vx, enc_vse32
from cocotb_tests.vector.vector_options import matrix_profile
from models.zvvm_ref import tile_word

CSR_DDC = 0x03F
CSR_MIE, CSR_MTVEC = 0x304, 0x305
CSR_MEPC, CSR_MCAUSE, CSR_MTVAL = 0x341, 0x342, 0x343
MRET = 0x30200073
CHERI_LOAD_FAULT, CHERI_STORE_FAULT = 33, 34
TIMER_IRQ = (1 << 63) | 7

SRC = DDR + 0x10000
DST = DDR + 0x20000
SCRATCH = 0x2000  # uncached memory
ELEMENTS = 32
ALLOWED = 16  # the bounds of ddc end here
STRIDE = 64  # an element to a cache line
SRC_DATA = pattern(0x35, STRIDE * ELEMENTS)
PACKED = words32(SRC_DATA)[:ELEMENTS]
STRIDED = words32(SRC_DATA)[:: STRIDE // 4]
OLD = 0xFFFF_FFFF


def yaddrw(rd: int, cs1: int, rs2: int) -> int:
    """Encode YADDRW rd, cs1, rs2."""
    return (0b0001011 << 25) | (rs2 << 20) | (cs1 << 15) | (rd << 7) | 0x7B


def ybndsw(rd: int, cs1: int, rs2: int) -> int:
    """Encode YBNDSW rd, cs1, rs2."""
    return (0b0011011 << 25) | (rs2 << 20) | (cs1 << 15) | (rd << 7) | 0x7B


def ytagr(rd: int, cs1: int) -> int:
    """Encode YTAGR rd, cs1."""
    return (0b1111010 << 25) | (4 << 20) | (cs1 << 15) | (rd << 7) | 0x7B


def enc_ly(rd: int, rs1: int, offset: int) -> int:
    """Encode LY rd, offset(rs1)."""
    return ((offset & 0xFFF) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x7B


def enc_sy(rs2: int, rs1: int, offset: int) -> int:
    """Encode SY rs2, offset(rs1)."""
    return (
        (((offset >> 5) & 0x7F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (2 << 12)
        | ((offset & 31) << 7)
        | 0x7B
    )


def bltz(rs: int, offset: int) -> int:
    """Encode BLT rs, x0 with a forward offset below 2048."""
    return (
        ((offset >> 5) << 25) | (rs << 15) | (4 << 12) | ((offset & 0x1E) << 7) | 0x63
    )


def enc_vsse32(vs3: int, rs1: int, rs2: int) -> int:
    """Encode VSSE32.V vs3, (rs1), rs2."""
    return enc_vlse32(vs3, rs1, rs2) | 0x20


def narrow(base: int) -> list[int]:
    """Make x21 the capability of the allowed elements at the address in ``base``.

    x20 keeps the whole ddc.
    """
    return [
        csrr(20, CSR_DDC),
        yaddrw(21, 20, base),
        addi(22, 0, STRIDE * ALLOWED),
        ybndsw(21, 21, 22),
    ]


def trap_code(boot: int, is_store: bool) -> tuple[Code, Code]:
    """Return a strided access that runs past ddc's bounds, and its handler."""
    c = Code(boot)
    handler = Code(boot + 0x200)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("handler", *li(2, handler.base), csrw(CSR_MTVEC, 2))
    c.put("mie", addi(2, 0, 0x80), csrw(CSR_MIE, 2))
    c.put("ptrs", *li(10, SRC), *li(11, DST), addi(12, 0, STRIDE))
    c.put("count", addi(18, 0, 0), addi(5, 0, ELEMENTS))
    c.put("mstatus", addi(2, 0, 0x608), csrw(CSR_MSTATUS, 2))  # VS = Dirty, MIE
    c.put("vset", vsetvli(0, 5, VT_E32_M8))
    if is_store:
        c.put("source", enc_vle32(8, 10))
        c.put("ddc", *narrow(11), csrw(CSR_DDC, 21))
        c.put("access", enc_vsse32(8, 11, 12))
    else:
        c.put("old", addi(3, 0, -1), enc_vmv_vx(8, 3))
        c.put("ddc", *narrow(10), csrw(CSR_DDC, 21))
        c.put("access", enc_vlse32(8, 10, 12))
    c.put("missed", SPIN)

    h = handler
    h.put("cause", csrr(7, CSR_MCAUSE))
    h.put("branch", bltz(7, 4 * 21))
    # The fault: report it under the whole ddc, then the loaded registers.
    h.put("fault", csrr(8, CSR_MEPC), csrr(9, CSR_MTVAL), csrr(13, CSR_VSTART))
    h.put("whole", csrw(CSR_DDC, 20), csrwi(CSR_VSTART, 0))
    for index, reg in enumerate((7, 8, 9, 13, 16, 17, 18)):
        h.put(f"report{index}", store(reg, 1, 0x10 + 8 * index, 3))
    h.put("group", lui(6, SCRATCH >> 12), addi(0, 0, 0), addi(0, 0, 0))
    if is_store:
        h.put("copy", enc_vlse32(16, 11, 12), enc_vse32(16, 6))
    else:
        h.put("copy", enc_vse32(8, 6), addi(0, 0, 0))
    h.put("done", FENCE, store(7, 1, 8, 3), SPIN)
    assert len(h.words) == 22, len(h.words)
    # The interrupt: record where it was taken and return to the access.
    h.words[1] = bltz(7, 4 * (len(h.words) - 1))
    h.put("irq", csrr(16, CSR_VSTART), csrr(17, CSR_MEPC), addi(18, 18, 1))
    h.put("irq_off", csrw(CSR_MIE, 0), MRET)
    return c, h


async def interrupted_fault(dut: Any, is_store: bool, element: int) -> int:
    """Raise MTIP while ``element`` runs. Return where the interrupt was taken.

    The index of the first element not yet done, or -1 when the access faulted
    without having been interrupted.
    """
    s = System(dut, coherence=True)
    code, handler = trap_code(s.boot, is_store)
    s.program(code.words, code.base)
    s.program(handler.words, handler.base)
    s.memory.update(enumerate(SRC_DATA, SRC))
    # Every element misses, and takes longer than an interrupt needs to stop
    # the access.
    s.read_delay = lambda addr: 60 if SRC <= addr < DST + STRIDE * ELEMENTS else 3
    await s.reset()
    await s.start_with_memory()
    head = dut.hart.cpu_inst.gen_vector_unit.u_vec_unit.u_head_mmu
    raised = False
    accessed: set[int] = set()

    def observe() -> None:
        nonlocal raised
        # The handler's copy is an access of the other kind.
        if int(dut.i_rst.value) or not int(head.run_q.value):
            return
        if bool(int(head.is_store_q.value)) != is_store:
            return
        current = int(head.run_elem_q.value)
        if int(head.o_desc_valid.value):
            accessed.add(current)
        # A reset leaves the run flag and the element of the last trial, so
        # they count only once this access has issued an element.
        raised = raised or (bool(accessed) and current >= element)

    s.before_edge = observe
    for _ in range(40000):
        await s.step()
        if raised:
            dut.i_interrupts.value = 2  # MTIP
        if any(addr == DONE for _, addr, _ in s.effects):
            break
    else:
        raise AssertionError(f"no report, {element=} {s.transactions[-8:]}")
    values = {addr: value for _, addr, value in s.effects}
    cause, epc, tval, vstart, irq_vstart, irq_epc, irqs = (
        values[MMIO + 0x10 + 8 * index] for index in range(7)
    )
    pc = code.pc["access"]
    base = DST if is_store else SRC
    assert cause == (CHERI_STORE_FAULT if is_store else CHERI_LOAD_FAULT), hex(cause)
    assert (epc, tval, vstart) == (pc, base + STRIDE * ALLOWED, ALLOWED), (
        hex(epc),
        hex(tval),
        vstart,
    )
    assert accessed == set(range(ALLOWED)), sorted(accessed)
    got = [values[SCRATCH + 4 * i] for i in range(ELEMENTS)]
    want = PACKED if is_store else STRIDED
    assert got[:ALLOWED] == want[:ALLOWED]
    assert got[ALLOWED:] == [0 if is_store else OLD] * (ELEMENTS - ALLOWED)
    assert irqs <= 1, irqs
    if not irqs:
        return -1
    if irq_epc != pc:
        # Taken ahead of the access: nothing was interrupted.
        return -1
    assert 0 <= irq_vstart <= ALLOWED, irq_vstart
    return irq_vstart


@cocotb.test()
async def interrupt_between_elements_then_capability_fault(dut: Any) -> None:
    """Resume at the interrupted element, then fault on the first refused one."""
    if not RVY_HYBRID:
        dut._log.info("not a hybrid RVY build: no ddc to narrow")
        return
    for is_store in (False, True):
        taken = {}
        for element in (1, 7, ALLOWED - 1, ALLOWED):
            taken[element] = await interrupted_fault(dut, is_store, element)
        dut._log.info("store=%s: vstart at the interrupt %s", is_store, taken)
        assert taken[1] > 0 and taken[7] >= 7, taken
        assert taken[ALLOWED - 1] in (ALLOWED - 1, ALLOWED), taken


def debug_code(boot: int) -> Code:
    """Set the vector state, spin while the debugger works, then report."""
    c = Code(boot)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("vs", addi(2, 0, 0x600), csrw(CSR_MSTATUS, 2))
    c.put("ptrs", *li(10, SRC), addi(12, 0, STRIDE), addi(5, 0, ELEMENTS))
    c.put("vset", vsetvli(0, 5, VT_E32_M8), addi(3, 0, -1), enc_vmv_vx(8, 3))
    c.put("sled", *[addi(0, 0, 0)] * 64)
    # Under the program's own ddc again, the same access completes.
    c.put("access", enc_vlse32(16, 10, 12))
    c.put("group", lui(6, SCRATCH >> 12), enc_vse32(8, 6), addi(6, 6, 0x100))
    c.put("group2", enc_vse32(16, 6), FENCE)
    c.put("done", store(5, 1, 8, 3))
    c.put("spin", SPIN)
    return c


class FaultBench(Bench):
    """A Bench whose program buffer may end in an exception."""

    expect_error = False

    def _observe(self) -> None:
        """Hide an expected command error from the base recorder's check."""
        if self.expect_error and int(self.dut.o_dbg_cmd_err.value):
            return
        super()._observe()


@cocotb.test()
async def capability_fault_in_debug_mode(dut: Any) -> None:
    """End a program buffer's refused access with an error and no other trace."""
    if not RVY_HYBRID:
        dut._log.info("not a hybrid RVY build: no ddc to narrow")
        return
    bench = FaultBench(dut)
    code = debug_code(bench.s.boot)
    bench.s.program(code.words, code.base)
    bench.s.memory.update(enumerate(SRC_DATA, SRC))
    await bench.start()
    await bench.until(
        lambda: code.pc["sled"] + 40 in bench.retired, 20000, "sled to fill the pipe"
    )
    await bench.halt()
    check_precise(bench, code)
    await bench.drain()
    traps = (CSR_MCAUSE, CSR_MEPC, CSR_MTVAL, CSR_DPC)
    before = await bench.read_csrs(*traps)
    await bench.progbuf([csrwi(CSR_VSTART, 3)])
    # Entry gave Debug Mode the whole ddc; narrow it to the allowed elements.
    await bench.progbuf([*narrow(10), csrw(CSR_DDC, 21)])

    head = bench.unit.u_head_mmu
    accessed: set[int] = set()
    record = bench.s.before_edge
    assert record is not None

    def observe() -> None:
        record()
        if int(head.run_q.value) and int(head.o_desc_valid.value):
            accessed.add(int(head.run_elem_q.value))

    bench.s.before_edge = observe
    bench.expect_error = True
    bench.s.program([enc_vlse32(8, 10, 12), csrwi(CSR_VSTART, 9)], PROGBUF)
    await bench.go(PROGBUF)
    await bench.until(bench.parked, 20000, "re-park after the fault")
    assert int(dut.o_dbg_cmd_err.value), "the refused access raised no error"
    bench.s.before_edge = record
    assert accessed == set(range(3, ALLOWED)), sorted(accessed)
    # As for any exception in Debug Mode, no trap CSR and no vstart is written,
    # and what follows in the program buffer does not run.
    # The next command clears the error.
    await bench.drain()
    assert (await bench.read_csrs(*traps)) == before
    bench.expect_error = False
    assert (await bench.read_csrs(CSR_VSTART)) == [3]
    await bench.progbuf([csrwi(CSR_VSTART, 0), csrw(CSR_DDC, 20)])
    await bench.resume()
    await bench.s.until_write(DONE)
    await bench.step(200)
    values = {addr: value for _, addr, value in bench.s.effects}
    want = STRIDED
    first = [values[SCRATCH + 4 * i] for i in range(ELEMENTS)]
    assert first[:3] == [OLD] * 3 and first[ALLOWED:] == [OLD] * (ELEMENTS - ALLOWED)
    assert first[3:ALLOWED] == want[3:ALLOWED]
    second = [values[SCRATCH + 0x100 + 4 * i] for i in range(ELEMENTS)]
    assert second == want


# The tile case. At SEW 32 and LMUL 1 a line of a tile is one element, and a
# leading dimension of four elements puts the lines 16 bytes apart: one on each
# capability granule. The natural leading dimension leaves no gap.
LINES = 8
KEPT = 5  # the bounds of ddc end three bytes into the element of line 5
GRANULE = 16
GAPLESS = 0x100  # from DST: four capabilities, a gapless tile on the first two
COPIED = 0x180  # from DST: two capabilities, overwritten with two loaded ones
HELD = [GRANULE * i for i in range(LINES)]
HELD += [GAPLESS + GRANULE * i for i in range(4)] + [COPIED, COPIED + GRANULE]


def tile_code(boot: int, is_store: bool) -> tuple[Code, Code]:
    """Return tile accesses over capabilities, the last refused, and the handler."""
    c = Code(boot)
    handler = Code(boot + 0x400)
    c.put("mmio", lui(1, MMIO >> 12))
    c.put("handler", *li(2, handler.base), csrw(CSR_MTVEC, 2))
    c.put("mstatus", addi(2, 0, 0x600), csrw(CSR_MSTATUS, 2))  # VS = Dirty
    c.put("ptrs", *li(10, SRC), *li(11, DST), addi(12, 0, GRANULE // 4))
    c.put("vset", addi(5, 0, LINES), vsetvli(0, 5, VT_E32_M1))
    c.put("whole", csrr(20, CSR_DDC))
    # Fill memory with a tagged capability, then load the pattern.
    c.put("tagged", *(enc_sy(20, 11, offset) for offset in HELD))
    c.put("source", enc_vle32(8, 10))
    c.put("gapless", addi(23, 11, GAPLESS), tile_word(True, False, 0, 1, 0, 23, 8))
    # Two capabilities go through the registers, which hold no tags.
    c.put("fetch", addi(24, 23, 2 * GRANULE), tile_word(False, False, 0, 1, 0, 24, 16))
    c.put("copy", addi(25, 11, COPIED), tile_word(True, False, 0, 1, 0, 25, 16))
    base = 11 if is_store else 10
    c.put("old", *([] if is_store else [addi(3, 0, -1), enc_vmv_vx(8, 3)]))
    c.put("narrow", yaddrw(21, 20, base), addi(22, 0, GRANULE * KEPT + 3))
    c.put("ddc", ybndsw(21, 21, 22), csrw(CSR_DDC, 21))
    c.put("access", tile_word(is_store, False, 0, 1, 12, base, 8))
    c.put("missed", SPIN)
    assert len(c.words) <= 0x100, len(c.words)

    h = handler
    h.put("trap", csrr(7, CSR_MCAUSE), csrr(8, CSR_MEPC), csrr(9, CSR_MTVAL))
    h.put("vstart", csrr(13, CSR_VSTART), csrw(CSR_DDC, 20), csrwi(CSR_VSTART, 0))
    for index, reg in enumerate((7, 8, 9, 13)):
        h.put(f"report{index}", store(reg, 1, 0x10 + 8 * index, 3))
    # The tag and the two doublewords of every granule, then the registers.
    h.put("scratch", lui(6, SCRATCH >> 12))
    for index, offset in enumerate(HELD):
        h.put(f"tag{index}", enc_ly(14, 11, offset), ytagr(15, 14))
        h.put(f"low{index}", store(15, 6, 24 * index, 3), load(16, 11, offset, 3))
        h.put(f"high{index}", load(17, 11, offset + 8, 3))
        h.put(f"words{index}", store(16, 6, 24 * index + 8, 3))
        h.put(f"words_high{index}", store(17, 6, 24 * index + 16, 3))
    h.put("group", addi(6, 6, 0x400), enc_vse32(8, 6))
    h.put("done", FENCE, store(7, 1, 8, 3), SPIN)
    return c, h


@cocotb.test()
async def tile_capability_fault_and_tags(dut: Any) -> None:
    """Check that a tile clears the tags it writes, and nothing from a refused element."""
    if not RVY_HYBRID:
        dut._log.info("not a hybrid RVY build: no ddc to narrow")
        return
    assert matrix_profile(256).tile, "the design has no tile loads and stores"
    for is_store in (True, False):
        s = System(dut, coherence=True)
        code, handler = tile_code(s.boot, is_store)
        s.program(code.words, code.base)
        s.program(handler.words, handler.base)
        s.memory.update(enumerate(SRC_DATA, SRC))
        await s.reset()
        await s.start_with_memory()
        await s.until_write(DONE, 20000)
        values = {addr: value for _, addr, value in s.effects}
        base = DST if is_store else SRC
        cause, epc, tval, vstart = (values[MMIO + 0x10 + 8 * i] for i in range(4))
        assert cause == (CHERI_STORE_FAULT if is_store else CHERI_LOAD_FAULT), cause
        assert (epc, tval, vstart) == (
            code.pc["access"],
            base + GRANULE * KEPT,
            KEPT,
        ), (hex(epc), hex(tval), vstart)
        got = {
            offset: tuple(values[SCRATCH + 24 * i + 8 * j] for j in range(3))
            for i, offset in enumerate(HELD)
        }
        source = words32(SRC_DATA)
        # A capability no tile touched: its tag and its two doublewords.
        tag, low, high = whole = got[GAPLESS + 3 * GRANULE]
        assert tag == 1 and high, whole
        want = {offset: whole for offset in HELD}
        for line in range(KEPT if is_store else 0):
            # Four bytes written: the granule's tag is gone, its rest is not.
            want[GRANULE * line] = (0, low >> 32 << 32 | source[line], high)
        for i in range(2):
            pair = [source[4 * i + j] | source[4 * i + j + 1] << 32 for j in (0, 2)]
            want[GAPLESS + GRANULE * i] = (0, pair[0], pair[1])
            want[COPIED + GRANULE * i] = (0, low, high)
        wrong = {hex(o): (got[o], want[o]) for o in HELD if got[o] != want[o]}
        assert not wrong, wrong
        group = [values[SCRATCH + 0x400 + 4 * i] for i in range(LINES)]
        if is_store:
            assert group == source[:LINES]
        else:
            loaded = [source[GRANULE // 4 * line] for line in range(KEPT)]
            assert group == loaded + [OLD] * (LINES - KEPT), [hex(v) for v in group]
