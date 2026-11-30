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

"""Fast checks for the directed TestRIG gap traces."""

import importlib
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TRACES_DIR = REPO_ROOT / "verif" / "testrig" / "traces"
README_PATH = REPO_ROOT / "verif" / "testrig" / "README.md"

testrig = importlib.import_module("test_testrig")
svinval = testrig.svinval

GAP_TRACES = (
    "pte_store_load.S",
    "va_alias_store_load.S",
    "svpbmt_nc_io_order.S",
    "cbo_pending_stores.S",
)


def _trace_words(name: str) -> list[int]:
    lines = (TRACES_DIR / name).read_text(encoding="utf-8").splitlines()
    return [int(line.split()[1], 16) for line in lines if line.startswith(".4byte")]


@pytest.mark.parametrize("name", GAP_TRACES)
def test_gap_traces_registered_and_noshrink(name: str) -> None:
    """Every directed gap trace is registered in README.md and protected by .noshrink."""
    path = TRACES_DIR / name
    assert path.is_file(), f"missing trace {path}"
    text = path.read_text(encoding="utf-8")
    assert f"traces/{name}" in README_PATH.read_text(encoding="utf-8")

    protected = False
    words = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == ".noshrink":
            protected = True
        elif stripped == ".shrink":
            protected = False
        elif stripped.startswith(".4byte"):
            assert protected, (name, line)
            words += 1
    assert words > 100
    assert protected


def test_pte_store_load_covers_ordered_and_unordered_cases() -> None:
    """pte_store_load.S covers SFENCE.VMA, full Svinval, and unordered loads."""
    words = _trace_words("pte_store_load.S")
    sfence_forms: set[tuple[bool, bool]] = set()
    sinval_forms: set[tuple[bool, bool]] = set()
    unordered_x0_loads = 0
    for word in words:
        if word & 0xFE007FFF == 0x12000073:
            rs1, rs2 = (word >> 15) & 31, (word >> 20) & 31
            sfence_forms.add((rs1 == 0, rs2 == 0))
        elif word & 0xFE007FFF == 0x16000073:
            rs1, rs2 = (word >> 15) & 31, (word >> 20) & 31
            sinval_forms.add((rs1 == 0, rs2 == 0))
        # ld x0, 0(rs1): opcode 0x03, funct3 3, rd 0, imm 0.
        elif word & 0xFFF07FFF == 0x00003003:
            unordered_x0_loads += 1

    assert svinval.SFENCE_W_INVAL in words
    assert svinval.SFENCE_INVAL_IR in words
    assert sfence_forms == {(False, False), (False, True), (True, False), (True, True)}
    assert sinval_forms == {(False, False), (False, True), (True, False), (True, True)}
    assert unordered_x0_loads >= 4


_MASK64 = (1 << 64) - 1
_MASK32 = (1 << 32) - 1
_MSTATUS_MPP_MASK = 0x1800
_MSTATUS_MPRV_MASK = 1 << 17
_MSTATUS_MODELED_MASK = _MSTATUS_MPP_MASK | _MSTATUS_MPRV_MASK
_MENVCFG_MODELED_MASK = (1 << 62) | 0xF0  # PBMTE, CBZE, CBCFE, CBIE
_SENVCFG_MODELED_MASK = 0xF0  # CBZE, CBCFE, CBIE
_MODELED_CSRS = frozenset(
    {
        0x10A,  # senvcfg
        0x180,  # satp
        0x300,  # mstatus
        0x302,  # medeleg
        0x305,  # mtvec
        0x30A,  # menvcfg
        0x341,  # mepc
        0x342,  # mcause
        0x343,  # mtval
    }
)
# FROST TestRIG physical memory regions (riscv_pkg.sv / verif/testrig/sail_frost.json):
# (base, end_exclusive, supports_fetch, supports_cbo_zero, supports_pte_read).
_PMA_REGIONS = (
    (0x0000_0000, 0x0002_0000, True, True, False),  # low BRAM (executable half)
    (0x0002_0000, 0x0004_0000, False, True, False),  # low BRAM (data-only half)
    (0x4000_0000, 0x4003_1000, False, False, False),  # MMIO device RAM
    (0x4400_0000, 0x4440_0000, False, False, False),  # APLIC device RAM
    (0x4800_0000, 0x4820_0000, False, False, False),  # IMSIC device RAM
    (0x8000_0000, 0xC000_0000, True, True, True),  # cached DDR
)


def _pma_region(pa: int) -> tuple[bool, bool, bool] | None:
    """Return (fetch_ok, cbo_zero_ok, pte_read_ok) for pa, or None if unmapped."""
    for base, end, fetch_ok, cbo_zero_ok, pte_read_ok in _PMA_REGIONS:
        if base <= pa < end:
            return (fetch_ok, cbo_zero_ok, pte_read_ok)
    return None


def _sv39_translate(
    va: int,
    eff_priv: int,
    satp: int,
    pbmte: bool,
    access: str,
    mem: dict[int, int | None],
    pt_pages: set[int],
) -> tuple[int, int] | str:
    """Translate va under bare or Sv39 (SUM=0, MXR=0); return (pa, pbmt) or fault text."""
    mode = (satp >> 60) & 0xF
    if eff_priv == 3 or mode == 0:
        return (va, 0)
    if mode != 8:
        return f"unsupported satp.MODE={mode}"
    if (va >> 38) not in (0, (1 << 26) - 1):
        return f"non-canonical Sv39 VA {va:#x}"

    ppn = satp & ((1 << 44) - 1)
    for level in (2, 1, 0):
        vpn = (va >> (12 + 9 * level)) & 0x1FF
        pte_pa = (ppn << 12) + vpn * 8
        pte_pma = _pma_region(pte_pa)
        if pte_pma is None or not pte_pma[2]:
            return f"PTE access fault at {pte_pa:#x}"
        pt_pages.add(pte_pa >> 12)
        pte = mem.get(pte_pa, 0)
        if pte is None:
            return f"unknown PTE contents at {pte_pa:#x}"

        v = pte & 1
        r = (pte >> 1) & 1
        w = (pte >> 2) & 1
        x = (pte >> 3) & 1
        u = (pte >> 4) & 1
        a = (pte >> 6) & 1
        d = (pte >> 7) & 1
        res_60_54 = (pte >> 54) & 0x7F
        pbmt = (pte >> 61) & 3
        n_bit = (pte >> 63) & 1
        pte_ppn = (pte >> 10) & ((1 << 44) - 1)
        if not v or (not r and w) or res_60_54 or n_bit:
            return f"invalid PTE {pte:#x} at level {level}"

        if not r and not x:
            if level == 0 or d or a or u or pbmt:
                return f"invalid non-leaf PTE {pte:#x} at level {level}"
            ppn = pte_ppn
            continue

        if level > 0 and (pte_ppn & ((1 << (9 * level)) - 1)):
            return f"misaligned superpage PTE {pte:#x} at level {level}"
        if pbmt == 3 or (pbmt != 0 and not pbmte):
            return f"invalid PBMT={pbmt} (PBMTE={int(pbmte)})"
        if eff_priv == 0 and not u:
            return f"U-mode access to S-only page {va:#x}"
        if eff_priv == 1 and u:
            return f"S-mode access to U-mode page {va:#x}"

        if access == "exec":
            if not x or not a or pbmt != 0:
                return f"exec permission fault at {va:#x}"
        elif access in ("load", "cmo"):
            if not r or not a:
                return f"{access} permission fault at {va:#x}"
        elif access == "store":
            if not w or not a or not d:
                return f"store permission fault at {va:#x}"
        elif access == "cbo_inval":
            if not r or not w or not a or not d or pbmt != 0:
                return f"cbo.inval permission fault at {va:#x}"
        elif access == "cbo_zero":
            if not w or not a or not d or pbmt != 0:
                return f"cbo.zero permission fault at {va:#x}"
        else:
            return f"unknown access kind {access}"

        shift = 12 + 9 * level
        pa = ((pte_ppn >> (9 * level)) << shift) | (va & ((1 << shift) - 1))
        return (pa, pbmt)

    return f"Sv39 walk did not terminate for {va:#x}"


def _apply_csr_write(
    current: int,
    funct3: int,
    rs1: int,
    regs: list[int | None],
    csr: int,
    index: int,
    word: int,
) -> int:
    """Apply any RV64 CSR write form (csrrw/s/c and immediate variants)."""
    if funct3 == 1:  # csrrw
        operand = regs[rs1]
        if operand is None:
            raise AssertionError(
                f"cannot determine operand x{rs1} for csrrw {csr:#x} "
                f"at word {index}: {word:#010x}"
            )
        return operand & _MASK64
    if funct3 in (2, 3):  # csrrs / csrrc
        if rs1 == 0:
            return current
        operand = regs[rs1]
        if operand is None:
            raise AssertionError(
                f"cannot determine operand x{rs1} for csr op {csr:#x} "
                f"at word {index}: {word:#010x}"
            )
        return (
            (current | operand) & _MASK64
            if funct3 == 2
            else (current & ~operand) & _MASK64
        )
    if funct3 == 5:  # csrrwi
        return rs1
    if funct3 == 6:  # csrrsi
        return (current | rs1) & _MASK64 if rs1 != 0 else current
    if funct3 == 7:  # csrrci
        return (current & ~rs1) & _MASK64 if rs1 != 0 else current
    raise AssertionError(
        f"unsupported CSR funct3={funct3} for {csr:#x} at word {index}: {word:#010x}"
    )


def _cbo_inval_modes(words: list[int]) -> set[tuple[int, int, int]]:
    """Decode privilege and menvcfg/senvcfg CBIE state at each cbo.inval.

    Soundness: only a closed set of non-branching RV64 instructions and modeled
    CSRs is accepted; any unmodeled instruction, unmodeled CSR, unmodeled CSR
    control bit, or unknown operand fails immediately rather than keeping stale
    register or privilege state. Every CSR read or write is checked against its
    architectural privilege and read-only bits, and every fetch, load, store,
    and CBO is checked against Sv39 translation, envcfg enables, alignment, and
    PMA bounds. Only the trace's modeled M-mode traps (ecall, CBIE=00 cbo.inval,
    and faulting cbo.zero) transition to M-mode, and any other trap fails, so
    every counted cbo.inval mode is guaranteed to match execution.
    """
    # The TestRIG preamble starts in M-mode at PC 0x100 with zeroed registers,
    # zeroed CSRs, and zeroed memory.
    regs: list[int | None] = [0] * 32
    mem: dict[int, int | None] = {}
    pt_pages: set[int] = set()
    pt_dirty = False
    pc = 0x100
    priv = 3
    mstatus = 0
    medeleg = 0
    mtvec = 0
    menvcfg = 0
    senvcfg = 0
    satp = 0
    mepc = 0
    inval_modes: set[tuple[int, int, int]] = set()

    def _trap_to_m() -> None:
        nonlocal pc, priv, mstatus, mepc
        mepc = pc
        mstatus = (mstatus & ~_MSTATUS_MPP_MASK) | (priv << 11)
        priv = 3
        pc = mtvec

    def _eff_data_priv() -> int:
        if priv == 3 and (mstatus & _MSTATUS_MPRV_MASK):
            return (mstatus >> 11) & 3
        return priv

    def _translate_checked(
        va: int, eff_priv: int, access: str, index: int, word: int
    ) -> tuple[int, int]:
        if eff_priv < 3 and ((satp >> 60) & 0xF) == 8 and pt_dirty:
            raise AssertionError(
                f"translated {access} after unordered page-table/satp update "
                f"at word {index}: {word:#010x}"
            )
        translated = _sv39_translate(
            va, eff_priv, satp, bool((menvcfg >> 62) & 1), access, mem, pt_pages
        )
        if isinstance(translated, str):
            raise AssertionError(
                f"{access} fault at va={va:#x} (priv={eff_priv}) "
                f"at word {index}: {translated} ({word:#010x})"
            )
        return translated

    for index, word in enumerate(words):
        # 1. Check instruction fetch permission/PMA at current PC and privilege.
        if pc & 3:
            raise AssertionError(
                f"misaligned instruction pc={pc:#x} at word {index}: {word:#010x}"
            )
        if priv < 3 and ((satp >> 60) & 0xF) == 8 and pt_dirty:
            raise AssertionError(
                f"instruction fetch after unordered page-table/satp update "
                f"at word {index}: {word:#010x}"
            )
        fetch_res = _sv39_translate(
            pc, priv, satp, bool((menvcfg >> 62) & 1), "exec", mem, pt_pages
        )
        if isinstance(fetch_res, str):
            raise AssertionError(
                f"instruction fetch fault at pc={pc:#x} (priv={priv}) "
                f"at word {index}: {fetch_res} ({word:#010x})"
            )
        fetch_pa, _ = fetch_res
        fetch_pma = _pma_region(fetch_pa)
        if fetch_pma is None or not fetch_pma[0]:
            raise AssertionError(
                f"instruction fetch access fault at pa={fetch_pa:#x} (priv={priv}) "
                f"at word {index}: {word:#010x}"
            )

        opcode = word & 0x7F
        rd = (word >> 7) & 31
        funct3 = (word >> 12) & 7
        rs1 = (word >> 15) & 31
        rs2 = (word >> 20) & 31
        funct7 = (word >> 25) & 0x7F
        imm_i = (word >> 20) - (4096 if word & 0x80000000 else 0)
        imm_s_raw = ((word >> 25) << 5) | rd
        imm_s = imm_s_raw - (4096 if imm_s_raw & 0x800 else 0)
        next_pc = (pc + 4) & _MASK64

        if opcode == 0x37:  # lui
            if rd:
                regs[rd] = (
                    (word & 0xFFFFF000) | (-1 << 32 if word & 0x80000000 else 0)
                ) & _MASK64
        elif opcode == 0x13:  # OP-IMM (explicit whitelist)
            src = regs[rs1]
            if funct3 == 0:  # addi
                result = None if src is None else (src + imm_i) & _MASK64
            elif funct3 == 1 and (word >> 26) == 0:  # slli
                result = None if src is None else (src << (imm_i & 63)) & _MASK64
            elif funct3 == 4:  # xori
                result = None if src is None else (src ^ (imm_i & _MASK64)) & _MASK64
            elif funct3 == 5 and (word >> 26) == 0:  # srli
                result = None if src is None else src >> (imm_i & 63)
            elif funct3 == 6:  # ori
                result = None if src is None else (src | (imm_i & _MASK64)) & _MASK64
            elif funct3 == 7:  # andi
                result = None if src is None else (src & (imm_i & _MASK64)) & _MASK64
            else:
                raise AssertionError(
                    f"unmodeled instruction at word {index}: {word:#010x}"
                )
            if rd:
                regs[rd] = result
        elif opcode == 0x1B and funct3 == 0:  # addiw
            src = regs[rs1]
            if rd:
                if src is None:
                    regs[rd] = None
                else:
                    val32 = (src + imm_i) & _MASK32
                    regs[rd] = (
                        val32 | (-1 << 32 if val32 & 0x80000000 else 0)
                    ) & _MASK64
        elif opcode == 0x33:  # OP (explicit whitelist)
            src1, src2 = regs[rs1], regs[rs2]
            if (funct7, funct3) == (0x00, 0):  # add
                result = (
                    None if src1 is None or src2 is None else (src1 + src2) & _MASK64
                )
            elif (funct7, funct3) == (0x20, 0):  # sub
                result = (
                    None if src1 is None or src2 is None else (src1 - src2) & _MASK64
                )
            elif (funct7, funct3) == (0x00, 4):  # xor
                result = None if src1 is None or src2 is None else src1 ^ src2
            elif (funct7, funct3) == (0x00, 6):  # or
                result = None if src1 is None or src2 is None else src1 | src2
            elif (funct7, funct3) == (0x00, 7):  # and
                result = None if src1 is None or src2 is None else src1 & src2
            elif (funct7, funct3) == (0x01, 5):  # divu (never traps in RV64M)
                result = (
                    None
                    if src1 is None or src2 is None
                    else (_MASK64 if src2 == 0 else src1 // src2)
                )
            else:
                raise AssertionError(
                    f"unmodeled instruction at word {index}: {word:#010x}"
                )
            if rd:
                regs[rd] = result
        elif opcode == 0x03 and funct3 in (0, 1, 2, 3, 4, 5, 6):  # aligned integer load
            base = regs[rs1]
            if base is None:
                raise AssertionError(
                    f"unknown load base x{rs1} at word {index}: {word:#010x}"
                )
            size = 1 << (funct3 & 3)
            va = (base + imm_i) & _MASK64
            if va & (size - 1):
                raise AssertionError(
                    f"misaligned load va={va:#x} size={size} at word {index}: {word:#010x}"
                )
            pa, _ = _translate_checked(va, _eff_data_priv(), "load", index, word)
            if _pma_region(pa) is None:
                raise AssertionError(
                    f"load access fault at pa={pa:#x} at word {index}: {word:#010x}"
                )
            if rd:
                regs[rd] = None
        elif opcode == 0x23 and funct3 in (0, 1, 2, 3):  # aligned integer store
            base = regs[rs1]
            if base is None:
                raise AssertionError(
                    f"unknown store base x{rs1} at word {index}: {word:#010x}"
                )
            size = 1 << funct3
            va = (base + imm_s) & _MASK64
            if va & (size - 1):
                raise AssertionError(
                    f"misaligned store va={va:#x} size={size} at word {index}: {word:#010x}"
                )
            pa, _ = _translate_checked(va, _eff_data_priv(), "store", index, word)
            if _pma_region(pa) is None:
                raise AssertionError(
                    f"store access fault at pa={pa:#x} at word {index}: {word:#010x}"
                )
            val = regs[rs2]
            if funct3 == 3 and val is not None:
                mem[pa] = val
            else:
                mem[pa & ~7] = None
            page = pa >> 12
            if ((satp >> 60) & 0xF) == 8 and (
                page in pt_pages or page == (satp & ((1 << 44) - 1))
            ):
                pt_dirty = True
        elif (
            opcode == 0x0F
            and funct3 == 0
            and rd == 0
            and rs1 == 0
            and (word >> 28) == 0
        ):
            pass  # standard RV64I fence
        elif (word & 0x00007FFF) == 0x0000200F:  # Zicbom / Zicboz
            funct12 = (word >> 20) & 0xFFF
            m_cbie = (menvcfg >> 4) & 3
            s_cbie = (senvcfg >> 4) & 3
            m_cbcfe = (menvcfg >> 6) & 1
            s_cbcfe = (senvcfg >> 6) & 1
            m_cbze = (menvcfg >> 7) & 1
            s_cbze = (senvcfg >> 7) & 1
            if funct12 == 0x000:  # cbo.inval
                env_trap = (priv == 1 and m_cbie == 0) or (
                    priv == 0 and (m_cbie == 0 or s_cbie == 0)
                )
                if env_trap:
                    inval_modes.add((priv, m_cbie, s_cbie))
                    _trap_to_m()
                    regs[0] = 0
                    continue
                base = regs[rs1]
                if base is None:
                    raise AssertionError(
                        f"unknown cbo.inval base x{rs1} at word {index}: {word:#010x}"
                    )
                pa, _ = _translate_checked(
                    base, _eff_data_priv(), "cbo_inval", index, word
                )
                if _pma_region(pa) is None:
                    raise AssertionError(
                        f"cbo.inval access fault at pa={pa:#x} at word {index}: {word:#010x}"
                    )
                if (pa >> 12) in pt_pages:
                    raise AssertionError(
                        f"cbo.inval on active page-table page pa={pa:#x} at word {index}"
                    )
                if (
                    priv == 3
                    or (priv == 1 and m_cbie == 3)
                    or (priv == 0 and m_cbie == 3 and s_cbie == 3)
                ):
                    blk = pa & ~63
                    for off in range(0, 64, 8):
                        if blk + off in mem:
                            mem[blk + off] = None
                inval_modes.add((priv, m_cbie, s_cbie))
            elif funct12 in (0x001, 0x002):  # cbo.clean / cbo.flush
                if (priv == 1 and not m_cbcfe) or (
                    priv == 0 and not (m_cbcfe and s_cbcfe)
                ):
                    raise AssertionError(
                        f"cbo.clean/flush traps on CBCFE=0 (priv={priv}) "
                        f"at word {index}: {word:#010x}"
                    )
                base = regs[rs1]
                if base is None:
                    raise AssertionError(
                        f"unknown cbo.clean/flush base x{rs1} at word {index}: {word:#010x}"
                    )
                pa, _ = _translate_checked(base, _eff_data_priv(), "cmo", index, word)
                if _pma_region(pa) is None:
                    raise AssertionError(
                        f"cbo.clean/flush access fault at pa={pa:#x} "
                        f"at word {index}: {word:#010x}"
                    )
            elif funct12 == 0x004:  # cbo.zero (only faulting paths are modeled)
                cbze_trap = (priv == 1 and not m_cbze) or (
                    priv == 0 and not (m_cbze and s_cbze)
                )
                if cbze_trap:
                    _trap_to_m()
                    regs[0] = 0
                    continue
                base = regs[rs1]
                if base is None:
                    raise AssertionError(
                        f"unknown cbo.zero base x{rs1} at word {index}: {word:#010x}"
                    )
                eff_priv = _eff_data_priv()
                if eff_priv < 3 and ((satp >> 60) & 0xF) == 8 and pt_dirty:
                    raise AssertionError(
                        f"cbo.zero after unordered page-table/satp update "
                        f"at word {index}: {word:#010x}"
                    )
                cbo_res = _sv39_translate(
                    base,
                    eff_priv,
                    satp,
                    bool((menvcfg >> 62) & 1),
                    "cbo_zero",
                    mem,
                    pt_pages,
                )
                if isinstance(cbo_res, str):
                    _trap_to_m()
                    regs[0] = 0
                    continue
                pa, _ = cbo_res
                pma = _pma_region(pa)
                if pma is None or not pma[1]:
                    _trap_to_m()
                    regs[0] = 0
                    continue
                raise AssertionError(
                    f"retiring cbo.zero at pa={pa:#x} is unmodeled at word {index}: {word:#010x}"
                )
            else:
                raise AssertionError(
                    f"unmodeled instruction at word {index}: {word:#010x}"
                )
        elif word == 0x12000073:  # sfence.vma x0, x0
            if priv == 0:
                raise AssertionError(
                    f"sfence.vma traps in U-mode at word {index}: {word:#010x}"
                )
            if priv == 1 and ((mstatus >> 20) & 1):
                raise AssertionError(
                    f"sfence.vma traps on TVM=1 at word {index}: {word:#010x}"
                )
            pt_dirty = False
        elif word == 0x30200073:  # mret
            if priv != 3:
                raise AssertionError(
                    f"mret outside M-mode (priv={priv}) at word {index}: {word:#010x}"
                )
            mpp = (mstatus >> 11) & 3
            if mpp == 2:
                raise AssertionError(f"mret with reserved MPP=2 at word {index}")
            priv = mpp
            mstatus &= ~_MSTATUS_MPP_MASK  # mret clears MPP to U-mode (0)
            if mpp != 3:
                mstatus &= ~_MSTATUS_MPRV_MASK  # mret to <M clears MPRV
            pc = mepc
            regs[0] = 0
            continue
        elif word == 0x00000073:  # ecall -> M (medeleg is asserted 0)
            assert medeleg == 0
            _trap_to_m()
            regs[0] = 0
            continue
        elif opcode == 0x73 and funct3 in (1, 2, 3, 5, 6, 7):
            csr = (word >> 20) & 0xFFF
            writes_csr = funct3 in (1, 5) or rs1 != 0
            min_priv = (csr >> 8) & 3
            is_ro = ((csr >> 10) & 3) == 3
            # Check architectural CSR privilege and read-only rules on EVERY
            # read or write, independent of write intent.
            if min_priv == 2 or priv < min_priv:
                raise AssertionError(
                    f"CSR {csr:#x} access traps from priv={priv} "
                    f"at word {index}: {word:#010x}"
                )
            if is_ro and writes_csr:
                raise AssertionError(
                    f"write to read-only CSR {csr:#x} at word {index}: {word:#010x}"
                )
            if csr not in _MODELED_CSRS:
                raise AssertionError(
                    f"unmodeled CSR {csr:#x} at word {index}: {word:#010x}"
                )
            if csr == 0x180 and priv == 1 and ((mstatus >> 20) & 1):
                raise AssertionError(
                    f"satp access traps on TVM=1 at word {index}: {word:#010x}"
                )

            if writes_csr:
                if csr == 0x300:  # mstatus
                    next_mstatus = _apply_csr_write(
                        mstatus, funct3, rs1, regs, csr, index, word
                    )
                    if next_mstatus & ~_MSTATUS_MODELED_MASK:
                        raise AssertionError(
                            f"unmodeled mstatus bits {next_mstatus:#x} "
                            f"at word {index}: {word:#010x}"
                        )
                    if ((next_mstatus >> 11) & 3) == 2:
                        raise AssertionError(
                            f"reserved mstatus.MPP=2 write at word {index}: {word:#010x}"
                        )
                    mstatus = next_mstatus
                elif csr == 0x302:  # medeleg
                    next_medeleg = _apply_csr_write(
                        medeleg, funct3, rs1, regs, csr, index, word
                    )
                    if next_medeleg != 0:
                        raise AssertionError(
                            f"non-zero medeleg {next_medeleg:#x} is unmodeled "
                            f"at word {index}: {word:#010x}"
                        )
                    medeleg = next_medeleg
                elif csr == 0x305:  # mtvec
                    next_mtvec = _apply_csr_write(
                        mtvec, funct3, rs1, regs, csr, index, word
                    )
                    if next_mtvec & 3:
                        raise AssertionError(
                            f"non-direct mtvec {next_mtvec:#x} at word {index}: {word:#010x}"
                        )
                    mtvec = next_mtvec
                elif csr == 0x30A:  # menvcfg
                    next_menvcfg = _apply_csr_write(
                        menvcfg, funct3, rs1, regs, csr, index, word
                    )
                    if next_menvcfg & ~_MENVCFG_MODELED_MASK:
                        raise AssertionError(
                            f"unmodeled menvcfg bits {next_menvcfg:#x} "
                            f"at word {index}: {word:#010x}"
                        )
                    if ((next_menvcfg >> 4) & 3) == 2:
                        raise AssertionError(
                            f"reserved menvcfg.CBIE=10 write at word {index}: {word:#010x}"
                        )
                    menvcfg = next_menvcfg
                elif csr == 0x10A:  # senvcfg
                    next_senvcfg = _apply_csr_write(
                        senvcfg, funct3, rs1, regs, csr, index, word
                    )
                    if next_senvcfg & ~_SENVCFG_MODELED_MASK:
                        raise AssertionError(
                            f"unmodeled senvcfg bits {next_senvcfg:#x} "
                            f"at word {index}: {word:#010x}"
                        )
                    if ((next_senvcfg >> 4) & 3) == 2:
                        raise AssertionError(
                            f"reserved senvcfg.CBIE=10 write at word {index}: {word:#010x}"
                        )
                    senvcfg = next_senvcfg
                elif csr == 0x180:  # satp
                    next_satp = _apply_csr_write(
                        satp, funct3, rs1, regs, csr, index, word
                    )
                    mode = (next_satp >> 60) & 0xF
                    asid = (next_satp >> 44) & 0xFFFF
                    if mode not in (0, 8):
                        raise AssertionError(
                            f"unsupported satp.MODE={mode} at word {index}: {word:#010x}"
                        )
                    if mode == 8 and asid >= 512:
                        raise AssertionError(
                            f"satp ASID={asid} exceeds 9-bit width at word {index}: {word:#010x}"
                        )
                    if next_satp != satp:
                        pt_dirty = True
                    satp = next_satp
                elif csr == 0x341:  # mepc
                    next_mepc = _apply_csr_write(
                        mepc, funct3, rs1, regs, csr, index, word
                    )
                    mepc = next_mepc & ~1
                else:  # mcause / mtval
                    _apply_csr_write(0, funct3, rs1, regs, csr, index, word)
            if rd:
                regs[rd] = None
        else:
            raise AssertionError(f"unmodeled instruction at word {index}: {word:#010x}")

        pc = next_pc
        regs[0] = 0

    return inval_modes


def _section_word_index(header_prefix: str) -> int:
    """Return the first .4byte word index under a section comment in cbo_pending_stores.S."""
    lines = (
        (TRACES_DIR / "cbo_pending_stores.S").read_text(encoding="utf-8").splitlines()
    )
    target_line = next(
        i for i, line in enumerate(lines) if line.startswith(header_prefix)
    )
    return sum(1 for line in lines[:target_line] if line.startswith(".4byte"))


def _assert_cbo_pending_stores_coverage(words: list[int]) -> None:
    """Assert cbo_pending_stores covers all four CBO ops and S/U CBIE=01, 11, 00."""
    cbo_funct12 = {
        (word >> 20) & 0xFFF for word in words if (word & 0x00007FFF) == 0x0000200F
    }
    assert {0x000, 0x001, 0x002, 0x004}.issubset(cbo_funct12)

    inval_modes = _cbo_inval_modes(words)
    # M-mode invalidate, S-mode CBIE=01 / CBIE=11 / CBIE=00, and U-mode CBIE=01 / CBIE=11.
    assert any(p == 3 for p, _, _ in inval_modes)
    assert any(p == 1 and m == 1 for p, m, _ in inval_modes)
    assert any(p == 1 and m == 3 for p, m, _ in inval_modes)
    assert any(p == 1 and m == 0 for p, m, _ in inval_modes)
    assert any(p == 0 and m == 3 and s == 1 for p, m, s in inval_modes)
    assert any(p == 0 and m == 3 and s == 3 for p, m, s in inval_modes)


def test_cbo_pending_stores_covers_all_four_cbo_ops() -> None:
    """cbo_pending_stores.S covers all four CBO ops and S/U CBIE=01, 11, 00."""
    _assert_cbo_pending_stores_coverage(_trace_words("cbo_pending_stores.S"))


@pytest.mark.parametrize(
    ("replacement", "unknown_match"),
    (
        (0x30019073, None),  # csrw mstatus, x3 (x3=0x1800 -> MPP=M, runs in M-mode)
        (0x3001A073, None),  # csrs mstatus, x3 (x3=0x1800 -> MPP=M, runs in M-mode)
        (0x300C9073, "cannot determine operand x25"),  # csrw mstatus, x25 (loaded reg)
    ),
    ids=("csrw_mpp_m", "csrs_mpp_m", "csrw_unknown_reg"),
)
def test_cbo_pending_stores_privilege_guard_rejects_m_mode_regressions(
    replacement: int, unknown_match: str | None
) -> None:
    """Mutating U-mode CBIE=11 setup to enter M-mode or use an unknown operand must fail."""
    words = _trace_words("cbo_pending_stores.S")
    # Section 5f begins: addi x15, x0, 112; csrw senvcfg, x15; csrc mstatus, x3; ...
    csrc_index = _section_word_index("# 5f. U-mode ") + 2
    assert words[csrc_index] == 0x3001B073
    mutated = list(words)
    mutated[csrc_index] = replacement
    if unknown_match is None:
        assert (0, 3, 3) not in _cbo_inval_modes(mutated)
    with pytest.raises(AssertionError, match=unknown_match):
        _assert_cbo_pending_stores_coverage(mutated)


def test_cbo_pending_stores_privilege_guard_handles_csrrwi_mstatus() -> None:
    """Csrrwi to mstatus clears MPP=0 (U-mode), catching a broken S-mode CBIE=11 entry."""
    word_index = _section_word_index("# 4c. S-mode ")
    words = _trace_words("cbo_pending_stores.S")
    # Find csrs mstatus, x4 (0x30022073) in section 4c and replace with csrrwi x0, mstatus, 0.
    csrs_index = next(
        i for i in range(word_index, word_index + 12) if words[i] == 0x30022073
    )
    mutated = list(words)
    mutated[csrs_index] = 0x30005073  # csrrwi x0, mstatus, 0 -> MPP=0 (U) instead of S
    with pytest.raises(
        AssertionError, match=r"instruction fetch fault at pc=0x100 \(priv=0\)"
    ):
        _assert_cbo_pending_stores_coverage(mutated)


def test_cbo_pending_stores_guard_rejects_unmodeled_mop_reg_write() -> None:
    """Inserting mop.r.0 x15, x0 before csrw senvcfg, x15 must fail rather than keep stale x15."""
    words = _trace_words("cbo_pending_stores.S")
    csrc_index = _section_word_index("# 5f. U-mode ") + 2
    assert words[csrc_index] == 0x3001B073
    mutated = (
        words[: csrc_index + 1]
        + [0x81C047F3, 0x10A79073]  # mop.r.0 x15, x0; csrw senvcfg, x15
        + words[csrc_index + 1 :]
    )
    with pytest.raises(AssertionError, match="unmodeled instruction"):
        _assert_cbo_pending_stores_coverage(mutated)


@pytest.mark.parametrize(
    ("section_prefix", "expected_priv"),
    (
        ("# 5f. U-mode ", 0),
        ("# 4c. S-mode ", 1),
    ),
    ids=("u_mode_mstatus_read", "s_mode_mstatus_read"),
)
def test_cbo_pending_stores_guard_rejects_trapping_zero_source_csr_read(
    section_prefix: str, expected_priv: int
) -> None:
    """Inserting csrrs x0, mstatus, x0 right after S/U mret traps to M-mode and must fail."""
    word_index = _section_word_index(section_prefix)
    words = _trace_words("cbo_pending_stores.S")
    mret_index = next(
        i for i in range(word_index, word_index + 16) if words[i] == 0x30200073
    )
    mutated = (
        words[: mret_index + 1]
        + [0x30002073]  # csrrs x0, mstatus, x0 (M-only CSR read)
        + words[mret_index + 1 :]
    )
    with pytest.raises(
        AssertionError, match=f"CSR 0x300 access traps from priv={expected_priv}"
    ):
        _assert_cbo_pending_stores_coverage(mutated)


def test_svpbmt_and_va_alias_traces_exercise_target_ops() -> None:
    """svpbmt_nc_io_order.S and va_alias_store_load.S cover fences, CMOs, and aliases."""
    svpbmt_words = _trace_words("svpbmt_nc_io_order.S")
    # fence iorw, iorw (0x0ff0000f) and cbo.flush / cbo.clean.
    assert 0x0FF0000F in svpbmt_words
    cbo_ops = {
        (word >> 20) & 0xFFF
        for word in svpbmt_words
        if (word & 0x00007FFF) == 0x0000200F
    }
    assert {0x001, 0x002}.issubset(cbo_ops)

    alias_words = _trace_words("va_alias_store_load.S")
    # Stores and loads using multiple distinct base registers (VA1, VA2, VA_NEG, etc.).
    store_bases = {(word >> 15) & 31 for word in alias_words if (word & 0x7F) == 0x23}
    load_bases = {(word >> 15) & 31 for word in alias_words if (word & 0x7F) == 0x03}
    assert len(store_bases & load_bases) >= 6


@pytest.mark.parametrize(
    ("case", "expect_pass"),
    (
        ("legal_stale_old_translation", True),
        ("unordered_common_sentinel_corrupt", False),
        ("unordered_unexpected_trap", False),
        ("ordered_stale_after_fence", False),
    ),
)
def test_unordered_pte_load_engine_control(
    tmp_path: Path, case: str, expect_pass: bool
) -> None:
    """QCVEngine accepts legal stale translation on ld x0 while rejecting faults/post-fence staleness."""
    engine = shutil.which("QCVEngine")
    if engine is None:
        pytest.skip("QCVEngine is provided by the frost image")
    wire = testrig.rvfi_dii
    # sd x8, 24(x5) -> ld x0, 0(x10) -> ld x21, 8(x10) -> sfence.vma x10, x0 -> ld x22, 0(x10)
    words = [0x0082BC23, 0x00053003, 0x00853A83, svinval.sfence_vma(10, 0), 0x00053B03]
    trace = tmp_path / "unordered.S"
    trace.write_text(".noshrink\n" + "".join(f".4byte {w:#010x}\n" for w in words))

    errors: list[Exception] = []
    listeners = [socket.create_server(("127.0.0.1", 0)) for _ in range(2)]

    def serve(side: int) -> None:
        try:
            listeners[side].settimeout(10)
            with listeners[side].accept()[0] as peer:
                peer.settimeout(10)
                reader = wire.PacketReader(peer)
                records: list[bytes] = []
                while True:
                    try:
                        packet = wire.DiiPacket.decode(reader.read(8))
                    except EOFError:
                        break
                    if packet.is_version_query:
                        peer.sendall(wire.version_query_response())
                    elif packet.cmd == wire.CMD_SET_VERSION:
                        assert packet.insn == 2
                        peer.sendall(wire.version_ack(2))
                    elif packet.cmd == wire.CMD_END_OF_TRACE:
                        peer.sendall(
                            b"".join(records) + wire.RvfiRecord.halt_token().encode_v2()
                        )
                        records = []
                    else:
                        idx = len(records)
                        pc = 0x100 + 4 * idx
                        rec = wire.RvfiRecord(
                            order=idx,
                            insn=packet.insn,
                            mode=wire.MODE_SUPERVISOR,
                            pc_rdata=pc,
                            pc_wdata=pc + 4,
                        )
                        if idx == 0:
                            rec.mem_addr = 0x80012018
                            rec.mem_wmask = 0xFF
                            rec.mem_wdata = 0x200010C7
                        elif idx == 1:
                            # Side 0 reads new page (0xAAAA), side 1 legally reads old page (0x1111);
                            # rd is x0 so rd_addr/rd_wdata stay 0 unless side 1 erroneously traps.
                            if side == 1 and case == "unordered_unexpected_trap":
                                rec.trap, rec.pc_wdata = 1, 0x200
                            elif side == 0:
                                rec.mem_addr, rec.mem_rmask, rec.mem_rdata = (
                                    0x80004000,
                                    0xFF,
                                    0xAAAA,
                                )
                        elif idx == 2:
                            rec.rd_addr = 21
                            rec.rd_wdata = (
                                0xBAD0
                                if (
                                    side == 1
                                    and case == "unordered_common_sentinel_corrupt"
                                )
                                else 0x5555
                            )
                        elif idx == 4:
                            rec.rd_addr = 22
                            rec.rd_wdata = (
                                0x1111
                                if (side == 1 and case == "ordered_stale_after_fence")
                                else 0xAAAA
                            )
                        records.append(rec.encode_v2())
        except Exception as error:
            errors.append(error)

    workers = [
        threading.Thread(target=serve, args=(side,), daemon=True) for side in (0, 1)
    ]
    monitors = [
        testrig.TraceMonitor(name, listener.getsockname()[1], 10)
        for name, listener in zip(("Sail", "FROST"), listeners, strict=True)
    ]
    for worker in workers:
        worker.start()
    try:
        result = subprocess.run(
            [
                engine,
                "-a",
                str(monitors[0].port),
                "-b",
                str(monitors[1].port),
                "-t",
                str(trace),
                "-S",
                "-v",
                "1",
                "-s",
                str(tmp_path),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        for monitor in monitors:
            monitor.close()
        for listener, worker in zip(listeners, workers, strict=True):
            listener.close()
            worker.join(timeout=10)
    assert not errors
    assert all(not monitor.errors for monitor in monitors)
    assert (result.returncode == 0) == expect_pass, result.stdout + result.stderr
