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

"""Exercise cross-tier BRAM/DDR Sv39 fetch windows on the full SoC platform."""

from typing import Any

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from cocotb_tests.integration.test_platform_dma_reset import _start_dma
from encoders.instruction_encode import (
    Funct3,
    enc_b,
    enc_csrrc,
    enc_csrrs,
    enc_csrrw,
    enc_ecall,
    enc_fence,
    enc_fence_i,
    enc_i,
    enc_i_jalr,
    enc_i_load,
    enc_j,
    enc_lui,
    enc_mret,
    enc_s,
)

# Physical layout: BRAM code pages in [0x10000, 0x1F000), DDR pages in 0x8040_0000+,
# Sv39 page tables in 0x8010_0000+.
PB_L2 = 0x10000
PB_LO_E1 = 0x1B000
PB_LO_E2 = 0x1C000
PB_HI_E1 = 0x1D000
PB_HI_E2 = 0x1E000

PD_LO_E1 = 0x80400000
PD_LO_E2 = 0x80401000
PD_HI_E1 = 0x80402000
PD_HI_E2 = 0x80403000
PD_L2 = 0x80410000
PD_CALLER_L2 = 0x80411000

PT_ROOT = 0x80100000
PT_L1_0 = 0x80101000
PT_L0_0 = 0x80102000
PT_L1_1 = 0x80103000
PT_L0_1 = 0x80104000

VA_A = 0x40000000
VA_A_NEXT = 0x40001000
PTE_CODE = (1 << 0) | (1 << 3) | (1 << 6)  # V | X | A
PTE_RWX = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 6) | (1 << 7)


class CrossTierFetchFaultError(AssertionError):
    """A fetch window spanning BRAM and DDR raises a false instruction access fault."""


def _pte(pa: int, flags: int) -> int:
    return ((pa >> 12) << 10) | flags


def _lit64(reg: int, value: int) -> list[int]:
    """Load an unsigned 64-bit constant into reg using 11-bit chunks."""
    chunks = []
    v = value
    while v:
        chunks.append(v & 2047)
        v >>= 11
    insns = [enc_i(chunks.pop() if chunks else 0, 0, Funct3.ADD_SUB, reg)]
    for chunk in reversed(chunks):
        insns.append(enc_i(11, reg, Funct3.SLL, reg))
        if chunk:
            insns.append(enc_i(chunk, reg, Funct3.OR, reg))
    return insns


class _Asm:
    """Tiny word-addressed assembler with labels for the low-BRAM driver."""

    def __init__(self, base: int = 0) -> None:
        self.base = base
        self.words: list[int] = []
        self.labels: dict[str, int] = {}
        self.fixups: list[tuple[int, str, str, int, int, int]] = []

    def pc(self) -> int:
        return self.base + 4 * len(self.words)

    def label(self, name: str) -> None:
        assert name not in self.labels, name
        self.labels[name] = self.pc()

    def emit(self, word: int) -> None:
        self.words.append(word & 0xFFFFFFFF)

    def emit_all(self, words: list[int]) -> None:
        for w in words:
            self.emit(w)

    def j(self, rd: int, target: str) -> None:
        idx = len(self.words)
        self.words.append(0)
        self.fixups.append((idx, "j", target, rd, 0, 0))

    def b(self, rs1: int, rs2: int, funct3: int, target: str) -> None:
        idx = len(self.words)
        self.words.append(0)
        self.fixups.append((idx, "b", target, rs1, rs2, funct3))

    def la_low(self, rd: int, target: str) -> None:
        """Load a low-BRAM label address (< 2 GiB) with lui+addi."""
        idx = len(self.words)
        self.words.extend((0, 0))
        self.fixups.append((idx, "la", target, rd, 0, 0))

    def align(self, byte_addr: int) -> None:
        assert byte_addr >= self.pc() and byte_addr % 4 == 0
        while self.pc() < byte_addr:
            self.emit(0)

    def resolve(self) -> list[tuple[int, int]]:
        for idx, kind, target, a, b, c in self.fixups:
            pc = self.base + 4 * idx
            dest = self.labels[target]
            if kind == "j":
                self.words[idx] = enc_j(a, dest - pc)
            elif kind == "b":
                self.words[idx] = enc_b(b, a, c, dest - pc)
            else:
                lo = dest & 0xFFF
                if lo >= 0x800:
                    lo -= 0x1000
                hi = (dest - lo) >> 12
                self.words[idx] = enc_lui(a, hi)
                self.words[idx + 1] = enc_i(lo, a, Funct3.ADD_SUB, a)
        return [(self.base + 4 * i, w) for i, w in enumerate(self.words)]


def _page_words_e1() -> list[tuple[int, int]]:
    """Page A layout for E1 (+0x000), E1b (+0x020) and Control (+0x040)."""
    return [
        # +0x000: li a0,0 ; j +0xFF8 (-> +0xFFC)
        (0x000, enc_i(0, 0, Funct3.ADD_SUB, 10)),
        (0x004, enc_j(0, 0xFF8)),
        # +0x020: li a0,0 ; beq x0,x0,+0xFD8 (-> +0xFFC)
        (0x020, enc_i(0, 0, Funct3.ADD_SUB, 10)),
        (0x024, enc_b(0, 0, Funct3.BEQ, 0xFD8)),
        # +0x040: li a0,0 ; j +0xFAC (-> +0xFF0)
        (0x040, enc_i(0, 0, Funct3.ADD_SUB, 10)),
        (0x044, enc_j(0, 0xFAC)),
        (0xFF0, enc_i(0, 0, Funct3.ADD_SUB, 0)),
        (0xFF4, enc_i(0, 0, Funct3.ADD_SUB, 0)),
        (0xFF8, enc_i(0, 0, Funct3.ADD_SUB, 0)),
        (0xFFC, enc_i(1, 10, Funct3.ADD_SUB, 10)),  # addi a0, a0, 1
    ]


def _page_words_e2() -> list[tuple[int, int]]:
    """Page A layout for spanning E2 (+0x000) and E2b (+0x020)."""
    return [
        # +0x000: li a0,0 ; j +0xFFA (-> +0xFFE)
        (0x000, enc_i(0, 0, Funct3.ADD_SUB, 10)),
        (0x004, enc_j(0, 0xFFA)),
        # +0x020: li a0,0 ; beq x0,x0,+0xFDA (-> +0xFFE)
        (0x020, enc_i(0, 0, Funct3.ADD_SUB, 10)),
        (0x024, enc_b(0, 0, Funct3.BEQ, 0xFDA)),
        # +0xFFC: c.nop (0x0001) | low half of addi a0, a0, 3 (0x0513) at +0xFFE
        (0xFFC, 0x05130001),
    ]


def _page_words_hi_e1() -> list[tuple[int, int]]:
    """Page A+1 layout for E1/E1b/Control."""
    return [
        (0x000, enc_i(2, 10, Funct3.ADD_SUB, 10)),  # addi a0, a0, 2
        (0x004, enc_ecall()),
    ]


def _page_words_hi_e2() -> list[tuple[int, int]]:
    """Page A+1 layout for spanning E2/E2b: high half 0x0035 at +0, ecall at +2."""
    return [
        (0x000, 0x00730035),
        (0x004, 0x00010000),
    ]


def _caller_l2_words() -> list[tuple[int, int]]:
    """S-mode launcher for the dirty-line FENCE.I variant (VA 0x42000)."""
    insns = (
        [enc_i(0, 0, Funct3.ADD_SUB, 10)]
        + _lit64(5, 0x41000)
        + _lit64(6, 0x40FFE)
        + [enc_i(0x020, 0, Funct3.ADD_SUB, 7)]
        + [enc_s(7, 5, Funct3.HALFWORD, 0), enc_fence_i(), enc_i_jalr(0, 6, 0)]
    )
    return [(4 * i, w) for i, w in enumerate(insns)]


def _build_driver_and_cases() -> tuple[
    list[tuple[int, int]], list[tuple[str, int, int, int, int]]
]:
    """Assemble the M-mode test driver and return BRAM words and case table."""
    cases: list[tuple[str, int, int, int, int]] = [
        (
            "ctrl_d2b",
            _pte(PD_LO_E1, PTE_CODE),
            _pte(PB_HI_E1, PTE_CODE),
            VA_A + 0x040,
            3,
        ),
        ("e1_d2b", _pte(PD_LO_E1, PTE_CODE), _pte(PB_HI_E1, PTE_CODE), VA_A + 0x000, 3),
        (
            "e1b_d2b",
            _pte(PD_LO_E1, PTE_CODE),
            _pte(PB_HI_E1, PTE_CODE),
            VA_A + 0x020,
            3,
        ),
        ("e2_d2b", _pte(PD_LO_E2, PTE_CODE), _pte(PB_HI_E2, PTE_CODE), VA_A + 0x000, 3),
        (
            "e2b_d2b",
            _pte(PD_LO_E2, PTE_CODE),
            _pte(PB_HI_E2, PTE_CODE),
            VA_A + 0x020,
            3,
        ),
        (
            "ctrl_b2d",
            _pte(PB_LO_E1, PTE_CODE),
            _pte(PD_HI_E1, PTE_CODE),
            VA_A + 0x040,
            3,
        ),
        (
            "e3_e1_b2d",
            _pte(PB_LO_E1, PTE_CODE),
            _pte(PD_HI_E1, PTE_CODE),
            VA_A + 0x000,
            3,
        ),
        (
            "e3_e1b_b2d",
            _pte(PB_LO_E1, PTE_CODE),
            _pte(PD_HI_E1, PTE_CODE),
            VA_A + 0x020,
            3,
        ),
        (
            "e3_e2_b2d",
            _pte(PB_LO_E2, PTE_CODE),
            _pte(PD_HI_E2, PTE_CODE),
            VA_A + 0x000,
            3,
        ),
        (
            "e3_e2b_b2d",
            _pte(PB_LO_E2, PTE_CODE),
            _pte(PD_HI_E2, PTE_CODE),
            VA_A + 0x020,
            3,
        ),
        ("l2_soc", _pte(PD_LO_E1, PTE_CODE), _pte(PB_HI_E1, PTE_CODE), 0x42000, 1),
    ]

    # Collect M-mode DDR writes (32-bit words for code pages, 64-bit dwords for PTs).
    ddr_writes32: list[tuple[int, int]] = []
    for base, words in (
        (PD_LO_E1, _page_words_e1()),
        (PD_LO_E2, _page_words_e2()),
        (PD_HI_E1, _page_words_hi_e1()),
        (PD_HI_E2, _page_words_hi_e2()),
        (PD_CALLER_L2, _caller_l2_words()),
    ):
        for off, w in words:
            ddr_writes32.append((base + off, w))

    pt_writes64: list[tuple[int, int]] = [
        (PT_ROOT + 8 * 0, _pte(PT_L1_0, 1)),
        (PT_ROOT + 8 * 1, _pte(PT_L1_1, 1)),
        (PT_L1_0 + 8 * 0, _pte(PT_L0_0, 1)),
        (PT_L1_1 + 8 * 0, _pte(PT_L0_1, 1)),
        (PT_L0_0 + 8 * 0x40, _pte(PB_L2, PTE_CODE | (1 << 1))),
        (PT_L0_0 + 8 * 0x41, _pte(PD_L2, PTE_RWX)),
        (PT_L0_0 + 8 * 0x42, _pte(PD_CALLER_L2, PTE_RWX)),
    ]

    a = _Asm(0)
    a.label("start")
    a.la_low(5, "trap_handler")
    a.emit(enc_csrrw(0, 0x305, 5))

    # Populate DDR code pages and Sv39 tables via M-mode stores.
    a.la_low(8, "ddr_words32")
    a.la_low(9, "ddr_words32_end")
    a.label("copy32")
    a.b(8, 9, Funct3.BGEU, "copy32_done")
    a.emit(enc_i_load(0, 8, Funct3.WORD, 5))  # lw t0, 0(s0) -> low32 addr
    a.emit(enc_i_load(4, 8, Funct3.WORD, 6))  # lw t1, 4(s0) -> high32 addr
    a.emit(enc_i(32, 6, Funct3.SLL, 6))
    a.emit(enc_i(32, 5, Funct3.SLL, 5))
    a.emit(enc_i(32, 5, Funct3.SRL_SRA, 5))
    a.emit((0x00 << 25) | (6 << 20) | (5 << 15) | (Funct3.OR << 12) | (5 << 7) | 0x33)
    a.emit(enc_i_load(8, 8, Funct3.WORD, 7))  # lw t2, 8(s0) -> data word
    a.emit(enc_s(7, 5, Funct3.WORD, 0))
    a.emit(enc_i(12, 8, Funct3.ADD_SUB, 8))
    a.j(0, "copy32")
    a.label("copy32_done")

    a.la_low(8, "pt_words64")
    a.la_low(9, "pt_words64_end")
    a.label("copy64")
    a.b(8, 9, Funct3.BGEU, "copy64_done")
    a.emit(enc_i_load(0, 8, Funct3.DOUBLEWORD, 5))
    a.emit(enc_i_load(8, 8, Funct3.DOUBLEWORD, 6))
    a.emit(enc_s(6, 5, Funct3.DOUBLEWORD, 0))
    a.emit(enc_i(16, 8, Funct3.ADD_SUB, 8))
    a.j(0, "copy64")
    a.label("copy64_done")

    # Enable Sv39 and publish stores.
    a.emit(enc_fence())
    a.emit(enc_fence_i())
    a.emit_all(_lit64(5, (8 << 60) | (PT_ROOT >> 12)))
    a.emit(enc_csrrw(0, 0x180, 5))
    a.emit(0x12000073)  # sfence.vma

    # Case loop: s0 = cursor, s1 = table end, s2 = L0_1 base, s3 = iter count, s4 = entry VA
    a.la_low(8, "case_table")
    a.la_low(9, "case_table_end")
    a.emit_all(_lit64(18, PT_L0_1))
    a.label("next_case")
    a.b(8, 9, Funct3.BGEU, "all_done")
    a.emit(enc_i_load(0, 8, Funct3.DOUBLEWORD, 5))  # pte_a
    a.emit(enc_i_load(8, 8, Funct3.DOUBLEWORD, 6))  # pte_b
    a.emit(enc_i_load(16, 8, Funct3.DOUBLEWORD, 20))  # entry_va
    a.emit(enc_i_load(24, 8, Funct3.DOUBLEWORD, 19))  # iters
    a.emit(enc_s(5, 18, Funct3.DOUBLEWORD, 0))
    a.emit(enc_s(6, 18, Funct3.DOUBLEWORD, 8))
    a.emit(enc_fence())
    a.emit(enc_fence_i())
    a.emit(0x12000073)  # sfence.vma

    a.label("next_iter")
    a.b(19, 0, Funct3.BEQ, "case_done")
    a.la_low(5, "after_case")
    a.emit(enc_csrrw(0, 0x340, 5))  # csrw mscratch, t0
    a.emit_all(_lit64(5, 0x1800))
    a.emit(enc_csrrc(0, 0x300, 5))
    a.emit_all(_lit64(5, 0x0800))
    a.emit(enc_csrrs(0, 0x300, 5))  # MPP = S
    a.emit(enc_csrrw(0, 0x341, 20))  # mepc = entry_va
    a.emit(enc_i(0, 0, Funct3.ADD_SUB, 10))
    a.emit(enc_mret())

    a.label("after_case")
    a.emit(enc_i(-1, 19, Funct3.ADD_SUB, 19))
    a.j(0, "next_iter")

    a.label("case_done")
    a.emit(enc_i(32, 8, Funct3.ADD_SUB, 8))
    a.j(0, "next_case")

    a.label("all_done")
    a.emit(enc_lui(5, 0x40000))
    a.emit(enc_i(0x55, 0, Funct3.ADD_SUB, 6))
    a.emit(enc_s(6, 5, Funct3.BYTE, 0))  # UART end-of-suite marker
    a.label("halt")
    a.j(0, "halt")

    a.align(0x400)
    a.label("trap_handler")
    a.emit(enc_lui(5, 0x40000))
    a.emit(enc_s(10, 5, Funct3.BYTE, 0))  # report a0[7:0] via UART
    a.emit(enc_fence())
    a.emit(enc_csrrs(6, 0x340, 0))
    a.emit(enc_csrrw(0, 0x341, 6))
    a.emit(enc_lui(6, 2))
    a.emit(enc_i(-2048, 6, Funct3.ADD_SUB, 6))  # 0x1800
    a.emit(enc_csrrs(0, 0x300, 6))
    a.emit(enc_mret())

    a.align(0x600)
    a.label("ddr_words32")
    for addr, word in ddr_writes32:
        a.emit(addr & 0xFFFFFFFF)
        a.emit((addr >> 32) & 0xFFFFFFFF)
        a.emit(word)
    a.label("ddr_words32_end")

    a.align(0x800)
    a.label("pt_words64")
    for addr, val in pt_writes64:
        a.emit(addr & 0xFFFFFFFF)
        a.emit((addr >> 32) & 0xFFFFFFFF)
        a.emit(val & 0xFFFFFFFF)
        a.emit((val >> 32) & 0xFFFFFFFF)
    a.label("pt_words64_end")

    a.align(0xA00)
    a.label("case_table")
    for _, pte_a, pte_b, entry_va, iters in cases:
        for val in (pte_a, pte_b, entry_va, iters):
            a.emit(val & 0xFFFFFFFF)
            a.emit((val >> 32) & 0xFFFFFFFF)
    a.label("case_table_end")

    assert a.pc() <= 0x2000, hex(a.pc())
    image = a.resolve()

    # Add static low-BRAM code pages loaded via the programming port.
    for base, words in (
        (PB_LO_E1, _page_words_e1()),
        (PB_LO_E2, _page_words_e2()),
        (PB_HI_E1, _page_words_hi_e1()),
        (PB_HI_E2, _page_words_hi_e2()),
        (PB_L2, [(0xFFC, 0x05130001)]),
    ):
        for off, w in words:
            image.append((base + off, w))
    return image, cases


# Fetch selects the word-0 provider for word 1, so soc_axi_slave refuses cross-tier reads.
@cocotb.test(expect_error=CrossTierFetchFaultError)
async def cross_tier_sv39_fetch(dut: Any) -> None:
    """Run all BRAM/DDR cross-tier fetch cases and the SoC L2 dirty-line variant."""
    image, cases = _build_driver_and_cases()
    ram = await _start_dma(dut, dut.i_clk, image=image)
    # Preload the unpatched DDR target in external DDR (offset 0x410000 from DDR_BASE).
    for off, word in ((0x410000, 0x00730010), (0x410004, 0x00010000)):
        for byte in range(4):
            ram.mem[off + byte] = (word >> (8 * byte)) & 255

    csr = dut.cpu.hart.cpu_inst.csr_file_inst
    traps: list[tuple[int, int, int]] = []
    uart_bytes: list[int] = []
    for _ in range(120000):
        await RisingEdge(dut.i_clk)
        if int(csr.i_trap_taken.value):
            await ReadOnly()
            traps.append(
                (int(csr.mcause.value), int(csr.mepc.value), int(csr.mtval.value))
            )
        if int(dut.o_uart_wr_en.value):
            await ReadOnly()
            val = int(dut.o_uart_wr_data.value)
            if val == 0x55 and len(uart_bytes) == len(traps):
                break
            uart_bytes.append(val)
    else:
        raise AssertionError(
            f"Suite timed out: traps={len(traps)} uart={len(uart_bytes)}"
        )

    assert len(traps) == len(uart_bytes) == sum(c[4] for c in cases)
    results: dict[str, list[tuple[int, int, int, int]]] = {}
    cursor = 0
    for name, _, _, _, iters in cases:
        items = [(*traps[cursor + k], uart_bytes[cursor + k]) for k in range(iters)]
        results[name] = items
        cursor += iters
        dut._log.info("%-12s -> %s", name, items)

    for ctrl_name in ("ctrl_d2b", "ctrl_b2d"):
        for cause, epc, _, a0 in results[ctrl_name]:
            assert (cause, epc, a0) == (9, VA_A_NEXT + 4, 3), (
                ctrl_name,
                results[ctrl_name],
            )

    faults = {
        name: items
        for name, items in results.items()
        if not name.startswith("ctrl_") and any(c == 1 for c, _, _, _ in items)
    }
    if faults:
        raise CrossTierFetchFaultError(
            f"Cross-tier fetches raised access faults: {faults}"
        )
    for name, items in results.items():
        if name != "l2_soc":
            for cause, _, _, a0 in items:
                assert (cause, a0) == (9, 3), (name, items)
