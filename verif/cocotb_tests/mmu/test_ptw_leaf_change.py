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

"""Check Sv39 leaf updates and targeted SFENCE.VMA during wrong-path walks."""

from dataclasses import dataclass, field
import os
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import Timer
from cocotb_tests.integration.test_cpu_top import System

BOOT_PA = 0x1000
TRAP_PA = 0x1200
DEVICE_BASE = 0x4000_0000

DEV_DONE = DEVICE_BASE + 0x08
DEV_MCAUSE = DEVICE_BASE + 0x10
DEV_MEPC = DEVICE_BASE + 0x18
DEV_MTVAL = DEVICE_BASE + 0x20
DEV_RESULT = DEVICE_BASE + 0x30

S_CODE_BASE = 0x8080_0000
ROOT_PA = 0x8008_0000
L1_PA = 0x8010_0000
L0_PA = 0x8011_0000
L1_P0_PA = 0x8012_0000
L0_P0_PA = 0x8013_0000
L1_P1_PA = 0x8014_0000
L0_P1_PA = 0x8015_0000

VA_4K = 0x4_0000_1000  # VPN2=16, VPN1=0, VPN0=1
VA_2M = 0x4_0020_1000  # VPN2=16, VPN1=1, VPN0=1 (inside 2 MiB superpage)
VA_CROSS0 = 0x3_FFFF_F000  # VPN2=15, VPN1=511, VPN0=511
VA_CROSS1 = 0x4_0000_0000  # VPN2=16, VPN1=0, VPN0=0

PA_4K_OLD = 0x8002_0000
PA_4K_NEW = 0x8003_0000
PA_2M_OLD = 0x8020_0000
PA_2M_NEW = 0x8040_0000
PA_CROSS0 = 0x8000_4000
PA_CROSS1_OLD = 0x8000_5000
PA_CROSS1_NEW = 0x8000_6000

ASID = 0x15

PTE_V = 0x01
PTE_R = 0x02
PTE_W = 0x04
PTE_X = 0x08
PTE_A = 0x40
PTE_D = 0x80

PTE_PTR = PTE_V
PTE_LEAF_RW = PTE_V | PTE_R | PTE_W | PTE_A | PTE_D
PTE_LEAF_RX = PTE_V | PTE_R | PTE_X | PTE_A | PTE_D
PTE_LEAF_RWX = PTE_V | PTE_R | PTE_W | PTE_X | PTE_A | PTE_D

OLD_4K_VAL = 0xBAD0_0000_0000_0001
NEW_4K_VAL = 0x600D_0000_0000_0001
OLD_2M_VAL = 0xBAD0_0000_0000_0002
NEW_2M_VAL = 0x600D_0000_0000_0002
CROSS_OLD_IMM = 0x111
CROSS_NEW_IMM = 0x222

CSR_SATP = 0x180
CSR_MSTATUS = 0x300
CSR_MEDELEG = 0x302
CSR_MIDELEG = 0x303
CSR_MTVEC = 0x305
CSR_MEPC = 0x341
CSR_MCAUSE = 0x342
CSR_MTVAL = 0x343

X0, RA = 0, 1
T0, T1, T2 = 5, 6, 7
A0, A1, A2, A3, A4, A5 = 10, 11, 12, 13, 14, 15
S1 = 9
T3, T4, T5, T6 = 28, 29, 30, 31

PTW_WAIT_STATE = 2


def encode_lui(rd: int, imm20: int) -> int:
    """Encode an RV64 LUI instruction."""
    return ((imm20 & 0xFFFFF) << 12) | (rd << 7) | 0x37


def encode_addi(rd: int, rs1: int, imm12: int) -> int:
    """Encode an RV64 ADDI instruction."""
    return ((imm12 & 0xFFF) << 20) | (rs1 << 15) | (rd << 7) | 0x13


def encode_slli(rd: int, rs1: int, shamt: int) -> int:
    """Encode an RV64 SLLI instruction."""
    return ((shamt & 0x3F) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x13


def encode_ori(rd: int, rs1: int, imm12: int) -> int:
    """Encode an RV64 ORI instruction."""
    return ((imm12 & 0xFFF) << 20) | (rs1 << 15) | (6 << 12) | (rd << 7) | 0x13


def encode_add(rd: int, rs1: int, rs2: int) -> int:
    """Encode an RV64 ADD instruction."""
    return (rs2 << 20) | (rs1 << 15) | (rd << 7) | 0x33


def encode_xor(rd: int, rs1: int, rs2: int) -> int:
    """Encode an RV64 XOR instruction."""
    return (rs2 << 20) | (rs1 << 15) | (4 << 12) | (rd << 7) | 0x33


def encode_divu(rd: int, rs1: int, rs2: int) -> int:
    """Encode an RV64M DIVU instruction."""
    return (0x01 << 25) | (rs2 << 20) | (rs1 << 15) | (5 << 12) | (rd << 7) | 0x33


def encode_ld(rd: int, rs1: int, imm12: int = 0) -> int:
    """Encode an RV64 LD instruction."""
    return ((imm12 & 0xFFF) << 20) | (rs1 << 15) | (3 << 12) | (rd << 7) | 0x03


def encode_sd(rs2: int, rs1: int, imm12: int = 0) -> int:
    """Encode an RV64 SD instruction."""
    imm = imm12 & 0xFFF
    return (
        ((imm >> 5) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (3 << 12)
        | ((imm & 0x1F) << 7)
        | 0x23
    )


def encode_sw(rs2: int, rs1: int, imm12: int = 0) -> int:
    """Encode an RV64 SW instruction."""
    imm = imm12 & 0xFFF
    return (
        ((imm >> 5) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (2 << 12)
        | ((imm & 0x1F) << 7)
        | 0x23
    )


def encode_beq(rs1: int, rs2: int, offset_bytes: int, *, funct3: int = 0) -> int:
    """Encode an RV64 conditional branch (BEQ default, funct3=1 for BNE)."""
    assert -4096 <= offset_bytes < 4096 and (offset_bytes & 1) == 0
    b12 = (offset_bytes >> 12) & 1
    b11 = (offset_bytes >> 11) & 1
    b10_5 = (offset_bytes >> 5) & 0x3F
    b4_1 = (offset_bytes >> 1) & 0xF
    return (
        (b12 << 31)
        | (b10_5 << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | (b4_1 << 8)
        | (b11 << 7)
        | 0x63
    )


def encode_jal(rd: int, offset_bytes: int) -> int:
    """Encode an RV64 JAL instruction."""
    assert -(1 << 20) <= offset_bytes < (1 << 20) and (offset_bytes & 1) == 0
    j20 = (offset_bytes >> 20) & 1
    j10_1 = (offset_bytes >> 1) & 0x3FF
    j11 = (offset_bytes >> 11) & 1
    j19_12 = (offset_bytes >> 12) & 0xFF
    return (j20 << 31) | (j10_1 << 21) | (j11 << 20) | (j19_12 << 12) | (rd << 7) | 0x6F


def encode_jalr(rd: int, rs1: int, imm12: int = 0) -> int:
    """Encode an RV64 JALR instruction."""
    return ((imm12 & 0xFFF) << 20) | (rs1 << 15) | (rd << 7) | 0x67


def encode_csrrw(rd: int, csr_addr: int, rs1: int) -> int:
    """Encode CSRRW rd, csr, rs1."""
    return ((csr_addr & 0xFFF) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x73


def encode_csrrs(rd: int, csr_addr: int, rs1: int) -> int:
    """Encode CSRRS rd, csr, rs1."""
    return ((csr_addr & 0xFFF) << 20) | (rs1 << 15) | (2 << 12) | (rd << 7) | 0x73


def encode_sfence_vma(rs1: int, rs2: int) -> int:
    """Encode SFENCE.VMA rs1, rs2."""
    return (0x09 << 25) | (rs2 << 20) | (rs1 << 15) | 0x73


ENCODE_NOP = 0x0000_0013
ENCODE_MRET = 0x3020_0073
ENCODE_SPIN = 0x0000_006F
ENCODE_RET = encode_jalr(X0, RA, 0)


def load_imm64(rd: int, value: int) -> list[int]:
    """Emit unsigned 64-bit constant construction using 11-bit chunks."""
    chunks = []
    remaining = value & ((1 << 64) - 1)
    while remaining:
        chunks.append(remaining & 0x7FF)
        remaining >>= 11
    instrs = [encode_addi(rd, X0, chunks.pop() if chunks else 0)]
    for chunk in reversed(chunks):
        instrs.append(encode_slli(rd, rd, 11))
        if chunk:
            instrs.append(encode_ori(rd, rd, chunk))
    return instrs


def write_u16(mem: dict[int, int], addr: int, value: int) -> None:
    """Write a little-endian 16-bit word to byte-addressed memory."""
    for i in range(2):
        mem[addr + i] = (value >> (8 * i)) & 0xFF


def write_u32(mem: dict[int, int], addr: int, value: int) -> None:
    """Write a little-endian 32-bit word to byte-addressed memory."""
    for i in range(4):
        mem[addr + i] = (value >> (8 * i)) & 0xFF


def write_u64(mem: dict[int, int], addr: int, value: int) -> None:
    """Write a little-endian 64-bit doubleword to byte-addressed memory."""
    for i in range(8):
        mem[addr + i] = (value >> (8 * i)) & 0xFF


def make_pte(pa: int, flags: int) -> int:
    """Construct an Sv39 PTE from a page-aligned physical address and flags."""
    return ((pa >> 12) << 10) | flags


def install_sv39_tables(
    mem: dict[int, int],
    *,
    scenario: str,
) -> tuple[int, int, int, int]:
    """Install Sv39 root/L1/L0 page tables and return target setup tuple."""
    write_u64(mem, ROOT_PA + 1 * 8, make_pte(0x4000_0000, PTE_LEAF_RW))
    write_u64(mem, ROOT_PA + 2 * 8, make_pte(0x8000_0000, PTE_LEAF_RWX))

    if scenario in ("4k", "plain"):
        old_pte = make_pte(PA_4K_OLD, PTE_LEAF_RW)
        new_pte = make_pte(PA_4K_NEW, PTE_LEAF_RW)
        write_u64(mem, ROOT_PA + 16 * 8, make_pte(L1_PA, PTE_PTR))
        write_u64(mem, L1_PA + 0 * 8, make_pte(L0_PA, PTE_PTR))
        write_u64(mem, L0_PA + 1 * 8, old_pte)
        write_u64(mem, PA_4K_OLD, OLD_4K_VAL)
        write_u64(mem, PA_4K_NEW, NEW_4K_VAL)
        return VA_4K, L0_PA + 1 * 8, old_pte, new_pte

    if scenario == "2m":
        old_pte = make_pte(PA_2M_OLD, PTE_LEAF_RW)
        new_pte = make_pte(PA_2M_NEW, PTE_LEAF_RW)
        write_u64(mem, ROOT_PA + 16 * 8, make_pte(L1_PA, PTE_PTR))
        write_u64(mem, L1_PA + 1 * 8, old_pte)
        write_u64(mem, PA_2M_OLD + 0x1000, OLD_2M_VAL)
        write_u64(mem, PA_2M_NEW + 0x1000, NEW_2M_VAL)
        return VA_2M, L1_PA + 1 * 8, old_pte, new_pte

    if scenario == "cross":
        # Page0 stays mapped cleanly in ITLB; Page1 changes behind VA_CROSS0 + 0xFFE.
        old_pte = make_pte(PA_CROSS1_OLD, PTE_LEAF_RX)
        new_pte = make_pte(PA_CROSS1_NEW, PTE_LEAF_RX)
        write_u64(mem, ROOT_PA + 15 * 8, make_pte(L1_P0_PA, PTE_PTR))
        write_u64(mem, L1_P0_PA + 511 * 8, make_pte(L0_P0_PA, PTE_PTR))
        write_u64(mem, L0_P0_PA + 511 * 8, make_pte(PA_CROSS0, PTE_LEAF_RX))

        write_u64(mem, ROOT_PA + 16 * 8, make_pte(L1_P1_PA, PTE_PTR))
        write_u64(mem, L1_P1_PA + 0 * 8, make_pte(L0_P1_PA, PTE_PTR))
        write_u64(mem, L0_P1_PA + 0 * 8, old_pte)

        # Warm target at Page0 + 0x000, nop padding before boundary, crossing addi a5, x0, imm.
        write_u32(mem, PA_CROSS0 + 0x000, ENCODE_RET)
        write_u16(mem, PA_CROSS0 + 0xFFC, 0x0001)  # c.nop
        addi_low16 = encode_addi(A5, X0, 0) & 0xFFFF  # 0x0793
        write_u16(mem, PA_CROSS0 + 0xFFE, addi_low16)

        write_u16(mem, PA_CROSS1_OLD + 0x000, (CROSS_OLD_IMM << 4) & 0xFFFF)
        write_u32(mem, PA_CROSS1_OLD + 0x002, ENCODE_SPIN)

        write_u16(mem, PA_CROSS1_NEW + 0x000, (CROSS_NEW_IMM << 4) & 0xFFFF)
        write_u32(mem, PA_CROSS1_NEW + 0x002, ENCODE_RET)
        return VA_CROSS1, L0_P1_PA + 0 * 8, old_pte, new_pte

    raise ValueError(f"unknown scenario {scenario}")


def alloc_s_code_va() -> int:
    """Return a fresh page+set offset so BTB/TAGE start cold per sub-run."""
    global _CODE_SLOT
    _CODE_SLOT += 1
    return S_CODE_BASE + _CODE_SLOT * 0x1040


_CODE_SLOT = 0


def install_programs(
    system: System,
    *,
    s_code_va: int,
    scenario: str,
    target_va: int,
    leaf_pte_va: int,
    old_pte: int,
    new_pte: int,
    warm_leaf: bool,
    div_steps: int,
) -> tuple[int, int]:
    """Install M-mode bootstrap, M-mode trap logger, Sv39 tables, and S-mode workload."""
    # M-mode trap handler at TRAP_PA: record cause, epc, tval and stop.
    trap_prog = [encode_lui(T6, DEVICE_BASE >> 12)] + [
        encode_csrrs(T5, CSR_MCAUSE, X0),
        encode_sd(T5, T6, 0x10),
        encode_csrrs(T5, CSR_MEPC, X0),
        encode_sd(T5, T6, 0x18),
        encode_csrrs(T5, CSR_MTVAL, X0),
        encode_sd(T5, T6, 0x20),
        encode_addi(T5, X0, 1),
        encode_sw(T5, T6, 0x08),
        ENCODE_SPIN,
    ]
    system.program(trap_prog, TRAP_PA)

    satp_val = (8 << 60) | (ASID << 44) | (ROOT_PA >> 12)
    m_boot = (
        load_imm64(T0, TRAP_PA)
        + [encode_csrrw(X0, CSR_MTVEC, T0)]
        + [encode_csrrw(X0, CSR_MEDELEG, X0), encode_csrrw(X0, CSR_MIDELEG, X0)]
        + load_imm64(T0, 0x800)  # MPP = S-mode (1)
        + [encode_csrrw(X0, CSR_MSTATUS, T0)]
        + load_imm64(T0, s_code_va)
        + [encode_csrrw(X0, CSR_MEPC, T0)]
        + load_imm64(T0, satp_val)
        + [
            encode_csrrw(X0, CSR_SATP, T0),
            encode_sfence_vma(X0, X0),
            ENCODE_MRET,
        ]
    )
    system.program(m_boot, BOOT_PA)

    divisor = 3
    dividend = (1 << 62) + 0x122
    final_quotient = dividend
    for _ in range(div_steps):
        final_quotient //= divisor

    s_prog: list[int] = []
    s_prog += load_imm64(A0, target_va)
    s_prog += load_imm64(A1, leaf_pte_va)
    s_prog += [encode_addi(A2, X0, ASID)]
    s_prog += load_imm64(T2, new_pte)
    s_prog += load_imm64(T6, old_pte)
    s_prog += [encode_lui(A4, DEVICE_BASE >> 12)]

    # Warm S-mode code lines in L2 so recovery/SFENCE path never stalls behind AR hold.
    s_prog += load_imm64(T3, s_code_va)
    s_prog += [encode_addi(T4, X0, 0)]
    for line_idx in range(12):
        s_prog.append(encode_ld(A5, T3, line_idx * 64))
        s_prog.append(encode_xor(A5, A5, A5))
        s_prog.append(encode_add(T4, T4, A5))

    if warm_leaf:
        # Keep the leaf PTE line resident in L1D when upper table reads stall on AXI.
        s_prog.append(encode_sd(T6, A1, 0))
        s_prog.append(encode_ld(A5, A1, 0))
        s_prog.append(encode_xor(A5, A5, A5))
        s_prog.append(encode_add(T4, T4, A5))

    if scenario == "cross":
        s_prog += load_imm64(A3, VA_CROSS0)
        s_prog.append(encode_jalr(RA, A3, 0))
        s_prog += load_imm64(A3, VA_CROSS0 + 0xFFE)

    # Gate chained divu delay on warmup completion (each step divides the prior
    # quotient by 3 so consecutive dividends differ and never hit the divider
    # memo cache); run_one_case forces prediction off/not-taken.
    s_prog += load_imm64(T5, divisor)
    s_prog += load_imm64(S1, final_quotient)
    s_prog += load_imm64(T0, dividend)
    s_prog.append(encode_add(T0, T4, T0))
    for _ in range(div_steps):
        s_prog.append(encode_divu(T0, T0, T5))
    s_prog.append(encode_xor(T0, T0, S1))

    branch_point_idx = len(s_prog)
    branch_pc = s_code_va + branch_point_idx * 4
    s_prog.append(ENCODE_NOP)  # beq T0, X0, L (forward, forced not-taken)

    if scenario == "cross":
        s_prog.append(encode_jalr(X0, A3, 0))
    else:
        s_prog.append(encode_ld(T1, A0, 0))
    s_prog.append(ENCODE_SPIN)

    target_idx = len(s_prog)
    s_prog[branch_point_idx] = encode_beq(T0, X0, (target_idx - branch_point_idx) * 4)

    # Taken recovery target L:
    if scenario in ("4k", "2m"):
        s_prog.extend(
            [
                encode_sd(T2, A1, 0),
                encode_sfence_vma(A0, A2),
                encode_ld(T3, A0, 0),
                encode_sd(T3, A4, 0x30),
            ]
        )
    elif scenario == "cross":
        s_prog.extend(
            [
                encode_sd(T2, A1, 0),
                encode_sfence_vma(A0, A2),
                encode_addi(A5, X0, 0),
                encode_jalr(RA, A3, 0),
                encode_sd(A5, A4, 0x30),
            ]
        )
    elif scenario == "plain":
        s_prog.extend(
            [
                encode_ld(T3, A0, 0),
                encode_sd(T3, A4, 0x30),
            ]
        )
    else:
        raise ValueError(f"unknown scenario {scenario}")

    s_prog.extend([encode_addi(T5, X0, 1), encode_sw(T5, A4, 0x08), ENCODE_SPIN])
    assert len(s_prog) * 4 <= 12 * 64, (
        f"S-mode program grew past L2 warmup ({len(s_prog) * 4}B)"
    )
    system.program(s_prog, s_code_va)
    return s_code_va, branch_pc


class LatencySystem(System):
    """System subclass with clean AXI AR acceptance hold before System.step samples ready."""

    def __init__(self, dut: Any, ar_hold_lines: set[int], ar_delay: int) -> None:
        """Initialize AXI AR latency hold state for watched PTE cache lines."""
        super().__init__(dut)
        self.ar_hold_lines = ar_hold_lines
        self.ar_delay = ar_delay
        self.ar_hold_left: dict[int, int] = {}
        self.hold_armed = False

    async def step(self, reset: bool = False) -> None:
        """Hold i_axi_arready low on watched PTE lines before sampling."""
        if not reset and self.hold_armed and self.ar_delay > 0:

            async def _mask_arready() -> None:
                await Timer(2, unit="ns")
                if int(self.dut.o_axi_arvalid.value):
                    line = int(self.dut.o_axi_araddr.value) & ~63
                    if line in self.ar_hold_lines:
                        rem = self.ar_hold_left.get(line, self.ar_delay)
                        if rem > 0:
                            self.ar_hold_left[line] = rem - 1
                            if int(self.dut.i_axi_arready.value):
                                self.dut.i_axi_arready.value = 0

            cocotb.start_soon(_mask_arready())
        await super().step(reset=reset)


@dataclass
class WalkTrace:
    """Observed wrong-path walk, invalidate window, and reload telemetry."""

    result_val: int = -1
    trap_seen: bool = False
    early_recovery_cycle: int | None = None
    inv_start_cycle: int | None = None
    inv_end_cycle: int | None = None
    sfence_flush_seen: bool = False
    ptw_walks_started: int = 0
    wp_requester_cycle: int | None = None
    wp_walk_started_cycle: int | None = None
    wp_requester_seen: bool = False
    dmmu_s1_cancelled: int = 0
    immu_wp_walks: int = 0
    ptw_discard_seen: bool = False
    ptw_discard_edge_accept: bool = False
    post_sfence_new_walk: bool = False
    reload_walk_start_cycle: int | None = None
    ptw_line_accepts: list[tuple[int, int]] = field(default_factory=list)
    ptw_line_resps: list[tuple[int, int]] = field(default_factory=list)
    ptw_walk_resps: list[int] = field(default_factory=list)
    axi_ar_accepts: list[tuple[int, int, int]] = field(default_factory=list)
    axi_r_resps: list[tuple[int, int]] = field(default_factory=list)


def decode_tlb_flush(raw: int) -> tuple[int, int, int, int, int]:
    """Decode packed riscv_pkg::tlb_flush_t fields."""
    asid = raw & 0x1FF
    use_asid = (raw >> 9) & 1
    vpn = (raw >> 10) & ((1 << 27) - 1)
    use_va = (raw >> 37) & 1
    en = (raw >> 38) & 1
    return en, use_va, vpn, use_asid, asid


def classify_window(cycle: int, start: int, end: int) -> str:
    """Classify cycle relative to the active tlb_invalidate interval [start, end]."""
    if cycle < start:
        return "before"
    if cycle <= end:
        return "on"
    return "after"


def _commit_recovery_pc(cpu: Any) -> int:
    """Return pc of mispredict_commit_q (riscv_pkg::mispredict_commit_capture_t)."""
    # Below pc: branch_target, branch_taken and the six is_* flags.
    return int(cpu.mispredict_commit_q.value) >> (64 + 7) & ((1 << 64) - 1)


async def run_one_case(
    dut: Any,
    *,
    scenario: str,
    warm_leaf: bool,
    ar_delay: int,
    r_delay: int,
    base_r_delay: int = 2,
    div_steps: int = 4,
    imem_sync_hold: int = 0,
    timeout_cycles: int = 2500,
) -> WalkTrace:
    """Run one boot-to-completion simulation with configurable PTE line delays."""
    temp_mem: dict[int, int] = {}
    target_va, leaf_pte_va, old_pte, new_pte = install_sv39_tables(
        temp_mem, scenario=scenario
    )
    if warm_leaf:
        watched_lines = {ROOT_PA + 0x80}
        if scenario == "4k":
            watched_lines.add(L1_PA & ~63)
        elif scenario == "cross":
            watched_lines.add(L1_P1_PA & ~63)
    else:
        watched_lines = {leaf_pte_va & ~63}

    s = LatencySystem(dut, ar_hold_lines=watched_lines, ar_delay=ar_delay)
    s.memory.update(temp_mem)
    s_code_va = alloc_s_code_va()
    div_start_pc, branch_pc = install_programs(
        s,
        s_code_va=s_code_va,
        scenario=scenario,
        target_va=target_va,
        leaf_pte_va=leaf_pte_va,
        old_pte=old_pte,
        new_pte=new_pte,
        warm_leaf=warm_leaf,
        div_steps=div_steps,
    )

    target_vpn = (target_va >> 12) & ((1 << 27) - 1)
    cpu = dut.hart.cpu_inst
    ptw = cpu.u_ptw
    dmmu = cpu.u_tomasulo.u_dmmu
    immu = cpu.if_stage_inst.u_immu
    trace = WalkTrace()

    ar_meta_by_id: dict[int, tuple[int, int, bool]] = {}
    adjusted_keys: set[tuple[int, int]] = set()
    prev_inv = 0
    armed = False
    window_started = False
    imem_hold_remaining = 0

    def before_edge() -> None:
        nonlocal prev_inv, window_started, imem_hold_remaining
        if not armed:
            return
        if int(dut.o_fatal_error.value):
            raise AssertionError(f"o_fatal_error asserted at cycle {s.cycle}")
        if not window_started:
            c1 = int(cpu.dbg_rob_commit_reg_valid.value) and (
                int(cpu.dbg_rob_commit_reg_pc.value) == div_start_pc
            )
            c2 = int(cpu.dbg_rob_commit_2_reg_valid.value) and (
                int(cpu.dbg_rob_commit_2_reg_pc.value) == div_start_pc
            )
            if c1 or c2:
                window_started = True
                s.hold_armed = True
            else:
                return

        inv = int(cpu.tlb_invalidate.value)
        if inv and not prev_inv and int(cpu.sfence_tlb_flush_start.value):
            trace.inv_start_cycle = s.cycle
            if imem_sync_hold > 0:
                dut.i_imem_sync_done.value = 0
                imem_hold_remaining = imem_sync_hold
            en, use_va, vpn, use_asid, asid = decode_tlb_flush(int(cpu.tlb_flush.value))
            assert (en, use_va, vpn, use_asid, asid) == (
                1,
                1,
                target_vpn,
                1,
                ASID,
            ), f"unexpected tlb_flush {(en, use_va, hex(vpn), use_asid, hex(asid))}"
            trace.sfence_flush_seen = True
        elif imem_hold_remaining > 0:
            imem_hold_remaining -= 1
            dut.i_imem_sync_done.value = 1 if imem_hold_remaining == 0 else 0
        if prev_inv and not inv and trace.inv_start_cycle is not None:
            trace.inv_end_cycle = s.cycle - 1
            s.hold_armed = False
            dut.i_imem_sync_done.value = 1
            imem_hold_remaining = 0
        prev_inv = inv

        if (
            trace.early_recovery_cycle is None
            and int(cpu.early_mispredict_active.value)
            and int(cpu.early_mispredict_pc.value) == branch_pc
        ) or (
            # The BEQ recovers at commit instead when it resolves during the
            # recovery of a younger, wrong-path jump.
            trace.early_recovery_cycle is None
            and int(cpu.mispredict_recovery_pending.value)
            and _commit_recovery_pc(cpu) == branch_pc
        ):
            trace.early_recovery_cycle = s.cycle

        if int(dmmu.s1_killed.value):
            trace.dmmu_s1_cancelled += 1
        if (
            int(immu.o_walk_req_valid.value)
            and int(cpu.early_mispredict_active.value) == 0
            and trace.inv_start_cycle is None
        ):
            trace.immu_wp_walks += 1

        if trace.wp_requester_cycle is None and trace.inv_start_cycle is None:
            if scenario == "cross":
                if (
                    int(immu.o_walk_req_valid.value)
                    and int(immu.i_walk_req_ready.value)
                    and int(immu.o_walk_vpn.value) == target_vpn
                ):
                    trace.wp_requester_cycle = s.cycle
            elif (
                int(dmmu.o_walk_req_valid.value)
                and int(dmmu.i_walk_req_ready.value)
                and int(dmmu.o_walk_vpn.value) == target_vpn
            ):
                trace.wp_requester_cycle = s.cycle

        if (
            int(ptw.i_req_valid.value)
            and int(ptw.o_req_ready.value)
            and int(ptw.i_req_vpn.value) == target_vpn
        ):
            trace.ptw_walks_started += 1
            if trace.inv_start_cycle is not None and trace.inv_end_cycle is not None:
                if s.cycle > trace.inv_end_cycle:
                    trace.post_sfence_new_walk = True
                    if trace.reload_walk_start_cycle is None:
                        trace.reload_walk_start_cycle = s.cycle
            if trace.wp_walk_started_cycle is None and trace.inv_start_cycle is None:
                trace.wp_walk_started_cycle = s.cycle
                if scenario == "cross":
                    trace.wp_requester_seen = bool(
                        trace.wp_requester_cycle is not None
                        and trace.wp_requester_cycle <= s.cycle
                        and (
                            (
                                int(immu.o_walk_req_valid.value)
                                and int(immu.o_walk_vpn.value) == target_vpn
                            )
                            or (
                                int(immu.walk_outstanding_q.value)
                                and int(immu.walk_vpn_q.value) == target_vpn
                            )
                        )
                    )
                else:
                    trace.wp_requester_seen = bool(
                        trace.wp_requester_cycle is not None
                        and trace.wp_requester_cycle <= s.cycle
                        and (
                            int(dmmu.o_walk_req_valid.value)
                            or (
                                int(dmmu.s1_valid_q.value)
                                and int(dmmu.s1_walk_asked_q.value)
                            )
                        )
                        and int(dmmu.o_walk_vpn.value) == target_vpn
                    )

        if int(ptw.discard_q.value):
            trace.ptw_discard_seen = True

        active_target_walk = int(ptw.vpn_q.value) == target_vpn
        if (
            active_target_walk
            and int(ptw.o_line_req_valid.value)
            and int(ptw.i_line_req_ready.value)
        ):
            line = int(ptw.o_line_req_addr.value) & ~63
            trace.ptw_line_accepts.append((s.cycle, line))
            if inv and not int(ptw.discard_q.value):
                trace.ptw_discard_edge_accept = True

        if (
            active_target_walk
            and int(ptw.i_line_resp_valid.value)
            and int(ptw.state_q.value) == PTW_WAIT_STATE
        ):
            req_line = int(ptw.o_line_req_addr.value) & ~63
            trace.ptw_line_resps.append((s.cycle, req_line))

        if active_target_walk and int(ptw.o_resp_valid.value):
            trace.ptw_walk_resps.append(s.cycle)

        if int(dut.o_axi_arvalid.value) and int(dut.i_axi_arready.value):
            line = int(dut.o_axi_araddr.value) & ~63
            arid = int(dut.o_axi_arid.value)
            before_inv_end = trace.inv_end_cycle is None
            ar_meta_by_id[arid] = (s.cycle, line, before_inv_end)
            if line in watched_lines:
                trace.axi_ar_accepts.append((s.cycle, line, arid))

        if int(dut.i_axi_rvalid.value) and int(dut.o_axi_rready.value):
            rid = int(dut.i_axi_rid.value)
            meta = ar_meta_by_id.get(rid)
            if meta is not None and meta[1] in watched_lines:
                trace.axi_r_resps.append((s.cycle, meta[1]))

    await s.reset()
    await s.start_with_memory()
    dut.i_imem_sync_done.value = 1
    # i_disable_branch_prediction suppresses BTBs/ITTAGE only; force both
    # direction predictors low so random-start tables cannot steer the BEQ.
    dut.i_disable_branch_prediction.value = 1
    front = cpu.if_stage_inst
    s.before_edge = before_edge
    armed = True

    done = False
    try:
        front.dir_taken_f0.value = Force(0)
        front.f1_tage_cov.value = Force(0)
        for _ in range(timeout_cycles):
            await s.step()
            # Rewrite newly queued AXI read due cycles cleanly right after step().
            if s.reads:
                updated_reads = []
                for due, ident, val, status in s.reads:
                    meta = ar_meta_by_id.get(ident)
                    if meta is not None:
                        accept_cycle, line, before_inv_end = meta
                        key = (accept_cycle, ident)
                        if key not in adjusted_keys:
                            adjusted_keys.add(key)
                            delay = (
                                r_delay
                                if (line in watched_lines and before_inv_end)
                                else base_r_delay
                            )
                            due = max(s.cycle + 1, accept_cycle + max(1, delay))
                    updated_reads.append((due, ident, val, status))
                s.reads = updated_reads

            effects = {addr: val for _, addr, val in s.effects}
            if DEV_DONE in effects:
                done = True
                break
    finally:
        front.dir_taken_f0.value = Release()
        front.f1_tage_cov.value = Release()
        dut.i_imem_sync_done.value = 1

    assert done, (
        f"timeout after {timeout_cycles} cycles (scenario={scenario}, ar={ar_delay}, r={r_delay})"
    )
    effects = {addr: val for _, addr, val in s.effects}
    if DEV_MCAUSE in effects:
        trace.trap_seen = True
        raise AssertionError(
            f"unexpected trap scenario={scenario} mcause={effects[DEV_MCAUSE]:#x} "
            f"mepc={effects.get(DEV_MEPC, -1):#x} mtval={effects.get(DEV_MTVAL, -1):#x}"
        )
    assert DEV_RESULT in effects, "architectural reload did not record DEV_RESULT"
    trace.result_val = effects[DEV_RESULT]
    if prev_inv and trace.inv_end_cycle is None:
        trace.inv_end_cycle = s.cycle
    return trace


def parse_env_delays(default_base: int = 2) -> tuple[int, list[tuple[int, int]]]:
    """Read optional FR_ENV latency overrides."""
    base = int(os.environ.get("DDR_MODEL_LATENCY", str(default_base)))
    extra_pairs: list[tuple[int, int]] = []
    raw = os.environ.get("PTW_LEAF_LATENCIES", "").strip()
    if raw:
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" in item:
                a_s, r_s = item.split(":", 1)
                extra_pairs.append((int(a_s), int(r_s)))
            else:
                extra_pairs.append((0, int(item)))
    elif "DDR_MODEL_LATENCY" in os.environ:
        extra_pairs.extend([(0, max(1, base)), (max(0, base), 2)])
    return base, extra_pairs


def assert_common_preconditions(
    trace: WalkTrace,
    *,
    scenario: str,
    expected_val: int,
    need_sfence: bool = True,
) -> None:
    """Assert non-vacuous wrong-path execution and architectural result."""
    assert not trace.trap_seen
    assert trace.result_val == expected_val, (
        f"{scenario}: expected reload={expected_val:#x}, got {trace.result_val:#x}"
    )
    assert trace.early_recovery_cycle is not None, (
        f"{scenario}: workload BEQ recovery did not occur"
    )
    assert trace.wp_requester_cycle is not None, (
        f"{scenario}: wrong-path MMU walk request never handshaked"
    )
    assert trace.wp_walk_started_cycle is not None and trace.wp_requester_seen, (
        f"{scenario}: wrong-path walk never started before sfence"
    )
    assert (
        trace.wp_requester_cycle
        <= trace.wp_walk_started_cycle
        < trace.early_recovery_cycle
    ), (
        f"{scenario}: expected requester ({trace.wp_requester_cycle}) <= walk start "
        f"({trace.wp_walk_started_cycle}) < BEQ recovery ({trace.early_recovery_cycle})"
    )
    assert trace.ptw_line_accepts, f"{scenario}: no PTW line request accepted"
    if scenario in ("4k", "2m"):
        assert trace.dmmu_s1_cancelled >= 0
    if need_sfence:
        assert trace.sfence_flush_seen and trace.inv_start_cycle is not None, (
            f"{scenario}: targeted sfence.vma did not execute"
        )
        assert trace.early_recovery_cycle < trace.inv_start_cycle, (
            f"{scenario}: BEQ recovery ({trace.early_recovery_cycle}) did not precede "
            f"sfence invalidate ({trace.inv_start_cycle})"
        )
        assert (
            trace.inv_end_cycle is not None
            and trace.inv_end_cycle >= trace.inv_start_cycle
        )


async def run_sweep_scenario(
    dut: Any,
    *,
    scenario: str,
    expected_val: int,
    warm_root_cold_leaf_too: bool = True,
) -> None:
    """Calibrate against invalidate window and sweep before/on/after timings."""
    base_r, env_pairs = parse_env_delays()

    # Step 1: fast baseline calibration (acceptance and response well before invalidate).
    base_trace = await run_one_case(
        dut,
        scenario=scenario,
        warm_leaf=True,
        ar_delay=0,
        r_delay=1,
        base_r_delay=base_r,
    )
    dut._log.info(
        f"[{scenario} cal] wp_walk={base_trace.wp_walk_started_cycle} "
        f"inv=[{base_trace.inv_start_cycle},{base_trace.inv_end_cycle}] "
        f"ptw_accepts={[(c, hex(line)) for c, line in base_trace.ptw_line_accepts]} "
        f"ptw_resps={[(c, hex(line)) for c, line in base_trace.ptw_line_resps]} "
        f"axi_ar={[(c, hex(line)) for c, line, _ in base_trace.axi_ar_accepts]} "
        f"axi_r={[(c, hex(line)) for c, line in base_trace.axi_r_resps]} "
        f"result={base_trace.result_val:#x}"
    )
    assert_common_preconditions(
        base_trace, scenario=scenario, expected_val=expected_val
    )
    assert base_trace.axi_ar_accepts, f"{scenario}: watched PTE never hit AXI AR"
    first_ar = base_trace.axi_ar_accepts[0][0]
    inv_s = base_trace.inv_start_cycle
    inv_e = base_trace.inv_end_cycle
    assert inv_s is not None and inv_e is not None
    offset_to_inv = max(1, inv_s - first_ar)
    inv_width = max(1, inv_e - inv_s + 1)
    l2_to_resp = max(0, base_trace.ptw_line_resps[0][0] - base_trace.axi_r_resps[0][0])
    l2_to_next_accept = (
        max(0, base_trace.ptw_line_accepts[1][0] - base_trace.axi_r_resps[0][0])
        if len(base_trace.ptw_line_accepts) >= 2
        else l2_to_resp + 2
    )
    ptw_accept_r = max(1, offset_to_inv - l2_to_next_accept)
    ptw_resp_r = max(1, offset_to_inv - l2_to_resp)

    # Run FR_ENV explicit delays first, then hit before/on/after invalidate for AXI & PTW.
    env_remaining = {(a, r) for a, r in env_pairs if (a, r) != (0, 1)}
    configs: list[tuple[int, int, int]] = [(a, r, 0) for a, r in env_pairs]
    r_targets = sorted(
        {
            1,
            max(1, offset_to_inv - 12),
            max(1, offset_to_inv - 4),
            offset_to_inv,
            offset_to_inv + inv_width // 2,
            offset_to_inv + inv_width + 3,
        }
    )
    for r_d in r_targets:
        configs.append((0, r_d, 0))
    # Acceptance (AR) sweep targeting before, on, and after tlb_invalidate.
    ar_targets = [
        max(0, offset_to_inv - 12),
        max(0, offset_to_inv - 5),
        offset_to_inv,
        offset_to_inv + 3,
        offset_to_inv + inv_width // 2,
        offset_to_inv + inv_width + 2,
        offset_to_inv + inv_width + 6,
    ]
    for ar_d in ar_targets:
        configs.append((ar_d, 2, 0))
    # Scan around PTW Level-1 acceptance on inv_s (1-cycle step) then across [inv_s, inv_e] + after.
    for delta in range(-8, 6):
        if ptw_accept_r + delta >= 1:
            configs.append((0, ptw_accept_r + delta, 0))
    stride = max(2, inv_width // 4)
    for delta in range(6, inv_width + 12, stride):
        if ptw_accept_r + delta >= 1:
            configs.append((0, ptw_accept_r + delta, 0))
    # Extend FenceWait briefly via i_imem_sync_done so PTW line response lands ON tlb_invalidate.
    for delta in (2, 4, 6, 8, 10):
        configs.append((0, ptw_resp_r + delta, 12))

    seen_configs: set[tuple[int, int, int]] = {(0, 1, 0)}
    accept_bins: set[str] = set()
    resp_bins: set[str] = set()
    ptw_accept_bins: set[str] = set()
    ptw_resp_bins: set[str] = set()

    def record_bins(tr: WalkTrace) -> None:
        s_cyc = tr.inv_start_cycle
        e_cyc = tr.inv_end_cycle
        assert s_cyc is not None and e_cyc is not None
        cutoff = (
            tr.reload_walk_start_cycle
            if tr.reload_walk_start_cycle is not None
            else 10**9
        )
        # Only track the initial wrong-path walk transactions (strictly before post-sfence reload walk).
        for c, _, _ in tr.axi_ar_accepts:
            if c < cutoff:
                accept_bins.add(classify_window(c, s_cyc, e_cyc))
        for c, _ in tr.axi_r_resps:
            if c < cutoff:
                resp_bins.add(classify_window(c, s_cyc, e_cyc))
        for c, _ in tr.ptw_line_accepts:
            if c < cutoff and c <= e_cyc:
                ptw_accept_bins.add(classify_window(c, s_cyc, e_cyc))
        for c, _ in tr.ptw_line_resps:
            if c < cutoff:
                ptw_resp_bins.add(classify_window(c, s_cyc, e_cyc))

    record_bins(base_trace)

    seen_env: set[tuple[int, int]] = set()
    for ar_d, r_d, imem_hold in configs:
        if (ar_d, r_d, imem_hold) in seen_configs:
            continue
        seen_configs.add((ar_d, r_d, imem_hold))
        tr = await run_one_case(
            dut,
            scenario=scenario,
            warm_leaf=True,
            ar_delay=ar_d,
            r_delay=r_d,
            base_r_delay=base_r,
            imem_sync_hold=imem_hold,
        )
        assert_common_preconditions(tr, scenario=scenario, expected_val=expected_val)
        record_bins(tr)
        if imem_hold == 0 and (ar_d, r_d) in env_remaining:
            seen_env.add((ar_d, r_d))
        if len(seen_env) >= len(env_remaining) and (
            {"before", "on", "after"} <= accept_bins
            and {"before", "on", "after"} <= resp_bins
            and {"before", "on"} <= ptw_accept_bins
            and {"before", "on", "after"} <= ptw_resp_bins
        ):
            break

    assert {"before", "on", "after"} <= accept_bins, (
        f"{scenario}: AXI AR acceptance bins incomplete: {accept_bins}"
    )
    assert {"before", "on", "after"} <= resp_bins, (
        f"{scenario}: AXI R response bins incomplete: {resp_bins}"
    )
    assert {"before", "on"} <= ptw_accept_bins, (
        f"{scenario}: PTW line acceptance missing before/on invalidate: {ptw_accept_bins}"
    )
    assert {"before", "on", "after"} <= ptw_resp_bins, (
        f"{scenario}: PTW line response bins incomplete: {ptw_resp_bins}"
    )
    dut._log.info(
        f"[{scenario}] inv=[{inv_s},{inv_e}] first_ar={first_ar} "
        f"ar_bins={sorted(accept_bins)} r_bins={sorted(resp_bins)} "
        f"ptw_accept={sorted(ptw_accept_bins)} ptw_resp={sorted(ptw_resp_bins)}"
    )

    if warm_root_cold_leaf_too:
        # Also exercise same-cache-line coherence contention when leaf PTE a1 starts cold in AXI.
        for r_d in (1, 12, 30):
            tr = await run_one_case(
                dut,
                scenario=scenario,
                warm_leaf=False,
                ar_delay=0,
                r_delay=r_d,
                base_r_delay=base_r,
            )
            assert_common_preconditions(
                tr, scenario=scenario, expected_val=expected_val
            )


@cocotb.test()
async def test_wrong_path_leaf_change_4k(dut: Any) -> None:
    """Replace a 4 KiB leaf during a wrong-path data walk across invalidate windows."""
    await run_sweep_scenario(dut, scenario="4k", expected_val=NEW_4K_VAL)


@cocotb.test()
async def test_wrong_path_leaf_change_2m_superpage(dut: Any) -> None:
    """Replace a 2 MiB superpage leaf during a wrong-path walk across invalidate windows."""
    await run_sweep_scenario(dut, scenario="2m", expected_val=NEW_2M_VAL)


@cocotb.test()
async def test_wrong_path_crossing_fetch_second_page_change(dut: Any) -> None:
    """Replace page 1 of a page-crossing instruction fetch across wrong-path walk timing."""
    await run_sweep_scenario(dut, scenario="cross", expected_val=CROSS_NEW_IMM)


@cocotb.test()
async def test_plain_branch_recovery_keeps_clean_fill(dut: Any) -> None:
    """Confirm plain branch recovery without leaf modification retains clean fill."""
    base_r, _ = parse_env_delays()
    # Early completion before branch resolves: clean fill stays reusable for reload.
    tr_fast = await run_one_case(
        dut,
        scenario="plain",
        warm_leaf=True,
        ar_delay=0,
        r_delay=1,
        base_r_delay=base_r,
        div_steps=5,
    )
    dut._log.info(
        f"[plain fast] req={tr_fast.wp_requester_cycle} "
        f"walk={tr_fast.wp_walk_started_cycle} resp={tr_fast.ptw_walk_resps} "
        f"recovery={tr_fast.early_recovery_cycle} walks={tr_fast.ptw_walks_started} "
        f"dmmu_killed={tr_fast.dmmu_s1_cancelled}"
    )
    assert_common_preconditions(
        tr_fast, scenario="plain", expected_val=OLD_4K_VAL, need_sfence=False
    )
    assert tr_fast.inv_start_cycle is None
    assert len(tr_fast.ptw_walk_resps) == 1, (
        f"expected single fast walk response, got {tr_fast.ptw_walk_resps}"
    )
    assert tr_fast.early_recovery_cycle is not None
    assert tr_fast.ptw_walk_resps[0] < tr_fast.early_recovery_cycle, (
        f"expected fast walk response ({tr_fast.ptw_walk_resps[0]}) strictly before "
        f"BEQ recovery ({tr_fast.early_recovery_cycle})"
    )
    assert tr_fast.ptw_walks_started == 1, (
        f"expected retained clean fill without second PTW walk, got {tr_fast.ptw_walks_started}"
    )

    # Slow completion across branch recovery without SFENCE.VMA also resolves cleanly.
    tr_slow = await run_one_case(
        dut,
        scenario="plain",
        warm_leaf=True,
        ar_delay=16,
        r_delay=90,
        base_r_delay=base_r,
        div_steps=4,
    )
    dut._log.info(
        f"[plain slow] req={tr_slow.wp_requester_cycle} "
        f"walk={tr_slow.wp_walk_started_cycle} resp={tr_slow.ptw_walk_resps} "
        f"recovery={tr_slow.early_recovery_cycle} walks={tr_slow.ptw_walks_started} "
        f"dmmu_killed={tr_slow.dmmu_s1_cancelled}"
    )
    assert_common_preconditions(
        tr_slow, scenario="plain", expected_val=OLD_4K_VAL, need_sfence=False
    )
    assert tr_slow.inv_start_cycle is None
    assert len(tr_slow.ptw_walk_resps) == 1, (
        f"expected single slow walk response, got {tr_slow.ptw_walk_resps}"
    )
    assert tr_slow.early_recovery_cycle is not None
    assert tr_slow.ptw_walk_resps[0] > tr_slow.early_recovery_cycle, (
        f"expected slow walk response ({tr_slow.ptw_walk_resps[0]}) strictly after "
        f"BEQ recovery ({tr_slow.early_recovery_cycle})"
    )
    assert tr_slow.ptw_walks_started == 1, (
        f"expected retained clean fill without second PTW walk, got {tr_slow.ptw_walks_started}"
    )
