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
import re
import shutil
import socket
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TRACES_DIR = REPO_ROOT / "verif" / "testrig" / "traces"
README_PATH = REPO_ROOT / "verif" / "testrig" / "README.md"

testrig = importlib.import_module("test_testrig")
preamble = importlib.import_module("testrig.preamble")
svinval = testrig.svinval

GAP_TRACES = (
    "pte_store_load.S",
    "va_alias_store_load.S",
    "svpbmt_nc_io_order.S",
    "cbo_pending_stores.S",
)

_SECTION_RE = re.compile(r"^#\s+([0-9]+[a-z])\.\s")
_WORD_DIRECTIVE_RE = re.compile(r"\.4byte\s+(0x[0-9a-fA-F]+|[0-9]+)")


@dataclass(frozen=True)
class _TraceInsn:
    word: int
    line_no: int
    section: str


def _read_trace_text(name: str) -> str:
    """Read a trace file preserving raw line endings without CR->LF translation."""
    return (TRACES_DIR / name).read_bytes().decode("utf-8")


def _parse_trace_text(text: str, *, require_noshrink: bool = True) -> list[_TraceInsn]:
    """Parse a directed .S trace strictly, rejecting unsupported directives and control chars."""
    insns: list[_TraceInsn] = []
    protected = False
    section = "setup"
    seen_sections: set[str] = set()
    # Split strictly on LF so CR/VT/FF cannot hide instructions from the guard
    # while QCVEngine ends # comments only at LF (Test.hs:280-303). Tabs are
    # accepted as whitespace, matching QCVEngine.
    for line_no, raw_line in enumerate(text.split("\n"), start=1):
        if any(
            (ord(ch) < 0x20 and ch != "\t")
            or 0x7F <= ord(ch) <= 0x9F
            or ch in ("\u2028", "\u2029")
            for ch in raw_line
        ):
            raise AssertionError(
                f"control character in trace line {line_no}: {raw_line!r}"
            )
        code = raw_line.split("#", 1)[0].strip()
        if not code:
            sec_match = _SECTION_RE.match(raw_line.lstrip())
            if sec_match is not None:
                sec_id = sec_match.group(1)
                if sec_id in seen_sections:
                    raise AssertionError(
                        f"duplicate section {sec_id!r} at line {line_no}"
                    )
                seen_sections.add(sec_id)
                section = sec_id
            continue
        if code == ".noshrink":
            protected = True
            continue
        if code == ".shrink":
            protected = False
            continue
        word_match = _WORD_DIRECTIVE_RE.fullmatch(code)
        if word_match is None:
            raise AssertionError(f"unsupported trace line {line_no}: {raw_line!r}")
        word = int(word_match.group(1), 0)
        if not (0 <= word <= 0xFFFF_FFFF):
            raise AssertionError(
                f"out-of-range .4byte value at line {line_no}: {raw_line!r}"
            )
        if require_noshrink and not protected:
            raise AssertionError(
                f"instruction outside .noshrink at line {line_no}: {raw_line!r}"
            )
        insns.append(_TraceInsn(word=word, line_no=line_no, section=section))
    if require_noshrink and not protected:
        raise AssertionError("trace ended outside .noshrink")
    return insns


def _trace_words(name: str) -> list[int]:
    return [insn.word for insn in _parse_trace_text(_read_trace_text(name))]


@pytest.mark.parametrize("name", GAP_TRACES)
def test_gap_traces_registered_and_noshrink(name: str) -> None:
    """Every directed gap trace is registered in README.md and protected by .noshrink."""
    path = TRACES_DIR / name
    assert path.is_file(), f"missing trace {path}"
    text = _read_trace_text(name)
    assert f"traces/{name}" in README_PATH.read_text(encoding="utf-8")
    insns = _parse_trace_text(text, require_noshrink=True)
    assert len(insns) > 100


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


@dataclass(frozen=True)
class _CboInvalEvent:
    section: str
    occurrence: int
    word_index: int
    line_no: int
    pc: int
    priv: int
    m_cbie: int
    s_cbie: int
    phys_line: int
    has_pending_store: bool
    has_delayed_store: bool


@dataclass(frozen=True)
class _ExpectedCboInval:
    section: str
    occurrence: int
    priv: int
    m_cbie: int
    s_cbie: int
    require_cached_ddr: bool
    require_pending_store: bool
    require_delayed_store: bool


# Regression floor preserving the delayed-store requirement (>=80 RUN steps).
# Each delayed-store chain in cbo_pending_stores.S uses five dependent
# divu / 3 steps starting from 2^64 - 1 (21+21+20+20+19 = 101 RUN steps cold,
# and 80 even if the first divide hit the single-entry memo cache).
_MIN_DELAY_RECURRENCE_STEPS = 80

_EXPECTED_CBO_INVAL_CASES = (
    _ExpectedCboInval("3a", 0, 3, 3, 0, True, True, True),
    _ExpectedCboInval("3b", 0, 3, 3, 0, True, True, True),
    # 3c targets uncached low BRAM: in the TestRIG build (CACHE_NORMAL_MEMORY=0,
    # VARIABLE_UNCACHED=1), BRAM stores are precise and cbo.inval is an ordered no-op.
    _ExpectedCboInval("3c", 0, 3, 3, 0, False, False, False),
    _ExpectedCboInval("4a", 0, 1, 1, 0, True, True, True),
    _ExpectedCboInval("4c", 0, 1, 3, 0, True, True, True),
    _ExpectedCboInval("4c", 1, 1, 3, 0, True, True, True),
    _ExpectedCboInval("5d", 0, 1, 0, 0, True, True, False),
    _ExpectedCboInval("5e", 0, 0, 3, 1, True, True, False),
    _ExpectedCboInval("5f", 0, 0, 3, 3, True, True, True),
    _ExpectedCboInval("5f", 1, 0, 3, 3, True, True, True),
)


def _is_cached_ddr_pa(pa: int) -> bool:
    """Return True if pa lies in the cached DDR aperture."""
    return 0x8000_0000 <= pa < 0xC000_0000


def _is_low_bram_pa(pa: int) -> bool:
    """Return True if pa lies in uncached low BRAM."""
    return 0x0000_0000 <= pa < 0x0004_0000


def _divu_recurrence_steps(
    dividend: int | None,
    divisor: int | None,
    memo_key: tuple[int, int] | None = None,
) -> tuple[int, bool]:
    """Return (radix-8 RUN steps, writes_memo) for unsigned DIVU in divider.sv.

    Unknown operands, division by zero, dividend < divisor, divisor == 1,
    dividend == divisor, single-entry memo hits, and power-of-two divisors take
    zero ST_RUN recurrence steps. Power-of-two divisors >= 2 and recurrence
    completions populate the single-entry magnitude-keyed memo cache.
    """
    if (
        dividend is None
        or divisor is None
        or divisor == 0
        or dividend < divisor
        or divisor == 1
        or dividend == divisor
    ):
        return 0, False
    if memo_key is not None and (dividend, divisor) == memo_key:
        return 0, False
    if (divisor & (divisor - 1)) == 0:
        return 0, True
    lz_a = 64 - dividend.bit_length()
    lz_b = 64 - divisor.bit_length()
    return ((lz_b - lz_a) // 3) + 1, True


def _analyze_cbo_pending_stores(insns: list[_TraceInsn]) -> list[_CboInvalEvent]:
    """Decode every cbo.inval's privilege, CBIE, and pending-store line state.

    Soundness: trace parsing splits strictly on LF, rejects non-tab control
    characters, accepts only .noshrink/.shrink and single .4byte words, and
    execution accepts only a closed set of non-branching RV64 instructions and
    modeled CSRs; any other directive, instruction, CSR, unmodeled CSR bit, or
    unknown operand fails immediately. Every CSR read or write is checked
    against its architectural privilege and read-only bits, and every fetch,
    load, store, and CBO is checked against Sv39 translation, envcfg enables,
    alignment, and PMA bounds starting at preamble.TEST_START_PC. Only the
    trace's modeled M-mode traps transition to M-mode, only cached-DDR PBMT=0
    stores are recorded as pending while loads, divu, precise uncached stores,
    and serializing ops clear pending-store state, and divider delay chains
    are checked against divider.sv's fast-exit and leading-zero-skip step
    counts.
    """
    # The TestRIG preamble starts in M-mode at preamble.TEST_START_PC (0x8000_0000)
    # with zeroed registers, Sail-reset CSRs, and zeroed memory.
    regs: list[int | None] = [0] * 32
    # Maps register -> (last_divu_idx, accumulated_recurrence_steps) or None.
    reg_div_delay: list[tuple[int, int] | None] = [None] * 32
    div_memo_key: tuple[int, int] | None = None
    mem: dict[int, int | None] = {}
    pt_pages: set[int] = set()
    pt_dirty = False
    # Maps cached-DDR 64-byte line -> (last_store_idx, last_delayed_store_idx).
    pending_stores: dict[int, tuple[int, int | None]] = {}
    pc: int = preamble.TEST_START_PC
    priv = 3
    mstatus = 0
    medeleg = 0
    mtvec = 0
    menvcfg = 0
    senvcfg = 0
    satp = 0
    mepc = 0
    inval_events: list[_CboInvalEvent] = []
    section_inval_counts: dict[str, int] = {}

    def _drain_pending_stores() -> None:
        nonlocal reg_div_delay
        pending_stores.clear()
        reg_div_delay = [None] * 32

    def _trap_to_m() -> None:
        nonlocal pc, priv, mstatus, mepc
        _drain_pending_stores()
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

    for index, insn in enumerate(insns):
        word = insn.word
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
                reg_div_delay[rd] = None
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
                reg_div_delay[rd] = reg_div_delay[rs1]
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
                reg_div_delay[rd] = reg_div_delay[rs1]
        elif opcode == 0x33:  # OP (explicit whitelist)
            src1, src2 = regs[rs1], regs[rs2]
            is_divu = False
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
                is_divu = True
                result = (
                    None
                    if src1 is None or src2 is None
                    else (_MASK64 if src2 == 0 else src1 // src2)
                )
            else:
                raise AssertionError(
                    f"unmodeled instruction at word {index}: {word:#010x}"
                )
            if is_divu:
                # An older store can drain while a younger multi-cycle divu
                # holds up retirement of a subsequent cbo.inval.
                pending_stores.clear()
                steps, writes_memo = _divu_recurrence_steps(src1, src2, div_memo_key)
                if writes_memo and src1 is not None and src2 is not None:
                    div_memo_key = (src1, src2)
            else:
                steps = 0
            if rd:
                regs[rd] = result
                d1, d2 = reg_div_delay[rs1], reg_div_delay[rs2]
                if is_divu:
                    prior_steps = max(
                        (
                            d[1]
                            for d in (d1, d2)
                            if d is not None and (index - d[0]) <= 4
                        ),
                        default=0,
                    )
                    if steps > 0:
                        reg_div_delay[rd] = (index, prior_steps + steps)
                    else:
                        reg_div_delay[rd] = None
                else:
                    if d1 is not None and d2 is not None:
                        reg_div_delay[rd] = d1 if d1[1] >= d2[1] else d2
                    else:
                        reg_div_delay[rd] = d1 if d1 is not None else d2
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
            pa, pbmt = _translate_checked(va, _eff_data_priv(), "load", index, word)
            if _pma_region(pa) is None:
                raise AssertionError(
                    f"load access fault at pa={pa:#x} at word {index}: {word:#010x}"
                )
            if pbmt != 0 or not _is_cached_ddr_pa(pa):
                _drain_pending_stores()
            else:
                # Any load in the store-to-invalidate window can wait for older
                # SQ entries to drain (e.g. a wider load overlapping a narrow
                # store) or stall retirement on a cache miss.
                pending_stores.clear()
            if rd:
                regs[rd] = None
                reg_div_delay[rd] = None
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
            pa, pbmt = _translate_checked(va, _eff_data_priv(), "store", index, word)
            if _pma_region(pa) is None:
                raise AssertionError(
                    f"store access fault at pa={pa:#x} at word {index}: {word:#010x}"
                )
            # Under FROST's TestRIG build (CACHE_NORMAL_MEMORY=0, VARIABLE_UNCACHED=1),
            # every store outside cached DDR or with PBMT!=0 is precise: it drains
            # all older stores, completes before retiring, and is never pending.
            if pbmt != 0 or not _is_cached_ddr_pa(pa):
                _drain_pending_stores()
            else:
                data_delay = reg_div_delay[rs2]
                is_delayed = (
                    data_delay is not None
                    and (index - data_delay[0]) <= 8
                    and data_delay[1] >= _MIN_DELAY_RECURRENCE_STEPS
                )
                phys_line = pa & ~63
                prev = pending_stores.get(phys_line)
                prev_delayed = prev[1] if prev is not None else None
                pending_stores[phys_line] = (
                    index,
                    index if is_delayed else prev_delayed,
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
            _drain_pending_stores()  # standard RV64I fence drains pending stores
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
                base = regs[rs1]
                if base is None:
                    raise AssertionError(
                        f"unknown cbo.inval base x{rs1} at word {index}: {word:#010x}"
                    )
                if reg_div_delay[rs1] is not None:
                    raise AssertionError(
                        f"cbo.inval address x{rs1} depends on divu at word {index}: {word:#010x}"
                    )
                pa, _ = _translate_checked(
                    base, _eff_data_priv(), "cbo_inval", index, word
                )
                if _pma_region(pa) is None:
                    raise AssertionError(
                        f"cbo.inval access fault at pa={pa:#x} at word {index}: {word:#010x}"
                    )
                phys_line = pa & ~63
                store_state = pending_stores.get(phys_line)
                has_pending_store = (
                    store_state is not None and (index - store_state[0]) <= 4
                )
                has_delayed_store = (
                    store_state is not None
                    and store_state[1] is not None
                    and (index - store_state[1]) <= 4
                )
                occ = section_inval_counts.get(insn.section, 0)
                section_inval_counts[insn.section] = occ + 1
                inval_events.append(
                    _CboInvalEvent(
                        section=insn.section,
                        occurrence=occ,
                        word_index=index,
                        line_no=insn.line_no,
                        pc=pc,
                        priv=priv,
                        m_cbie=m_cbie,
                        s_cbie=s_cbie,
                        phys_line=phys_line,
                        has_pending_store=has_pending_store,
                        has_delayed_store=has_delayed_store,
                    )
                )
                if env_trap:
                    _trap_to_m()
                    regs[0] = 0
                    reg_div_delay[0] = None
                    continue
                if (pa >> 12) in pt_pages:
                    raise AssertionError(
                        f"cbo.inval on active page-table page pa={pa:#x} at word {index}"
                    )
                if (
                    priv == 3
                    or (priv == 1 and m_cbie == 3)
                    or (priv == 0 and m_cbie == 3 and s_cbie == 3)
                ):
                    for off in range(0, 64, 8):
                        if phys_line + off in mem:
                            mem[phys_line + off] = None
                _drain_pending_stores()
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
                _drain_pending_stores()
            elif funct12 == 0x004:  # cbo.zero (only faulting paths are modeled)
                cbze_trap = (priv == 1 and not m_cbze) or (
                    priv == 0 and not (m_cbze and s_cbze)
                )
                if cbze_trap:
                    _trap_to_m()
                    regs[0] = 0
                    reg_div_delay[0] = None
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
                    reg_div_delay[0] = None
                    continue
                pa, _ = cbo_res
                pma = _pma_region(pa)
                if pma is None or not pma[1]:
                    _trap_to_m()
                    regs[0] = 0
                    reg_div_delay[0] = None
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
            _drain_pending_stores()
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
            _drain_pending_stores()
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
            _drain_pending_stores()
            if rd:
                regs[rd] = None
        else:
            raise AssertionError(f"unmodeled instruction at word {index}: {word:#010x}")

        pc = next_pc
        regs[0] = 0
        reg_div_delay[0] = None

    return inval_events


def _cbo_trace_lines() -> list[str]:
    text = _read_trace_text("cbo_pending_stores.S")
    assert text.endswith("\n")
    return text.split("\n")[:-1]


def _find_section_line(lines: list[str], header_prefix: str, hex_word: str) -> int:
    """Return the line index of `.4byte <hex_word>` inside the given section."""
    start = next(i for i, line in enumerate(lines) if line.startswith(header_prefix))
    needle = f".4byte {hex_word}"
    for i in range(start + 1, len(lines)):
        if _SECTION_RE.match(lines[i].lstrip()):
            break
        if lines[i].lstrip().startswith(needle):
            return i
    raise AssertionError(f"{needle!r} not found in section {header_prefix!r}")


def _assert_cbo_pending_stores_coverage(text: str) -> None:
    """Assert cbo_pending_stores covers all four CBO ops and every expected cbo.inval row."""
    insns = _parse_trace_text(text, require_noshrink=True)
    cbo_funct12 = {
        (insn.word >> 20) & 0xFFF
        for insn in insns
        if (insn.word & 0x00007FFF) == 0x0000200F
    }
    assert {0x000, 0x001, 0x002, 0x004}.issubset(cbo_funct12)

    events = _analyze_cbo_pending_stores(insns)
    observed = {(ev.section, ev.occurrence): ev for ev in events}
    expected_keys = {(row.section, row.occurrence) for row in _EXPECTED_CBO_INVAL_CASES}
    assert set(observed) == expected_keys, (
        f"cbo.inval case set mismatch: got {sorted(observed)}, expected {sorted(expected_keys)}"
    )
    for row in _EXPECTED_CBO_INVAL_CASES:
        ev = observed[(row.section, row.occurrence)]
        got_mode = (ev.priv, ev.m_cbie, ev.s_cbie)
        want_mode = (row.priv, row.m_cbie, row.s_cbie)
        assert got_mode == want_mode, (
            f"case {row.section}#{row.occurrence} (line {ev.line_no}, pc={ev.pc:#x}): "
            f"got (priv, m_cbie, s_cbie)={got_mode}, expected {want_mode}"
        )
        if row.require_cached_ddr:
            assert _is_cached_ddr_pa(ev.phys_line), (
                f"case {row.section}#{row.occurrence} (line {ev.line_no}): "
                f"cbo.inval targets {ev.phys_line:#x}, must target cached DDR"
            )
        else:
            assert _is_low_bram_pa(ev.phys_line), (
                f"case {row.section}#{row.occurrence} (line {ev.line_no}): "
                f"expected low-BRAM cbo.inval, got {ev.phys_line:#x}"
            )
        if row.require_pending_store:
            assert ev.has_pending_store, (
                f"case {row.section}#{row.occurrence} (line {ev.line_no}): "
                f"cbo.inval targets physical line {ev.phys_line:#x} "
                f"without an undrained cached-DDR same-line store"
            )
        if row.require_delayed_store:
            assert ev.has_delayed_store, (
                f"case {row.section}#{row.occurrence} (line {ev.line_no}): "
                f"cbo.inval targets physical line {ev.phys_line:#x} without a delayed same-line store"
            )


def test_cbo_pending_stores_covers_all_four_cbo_ops() -> None:
    """cbo_pending_stores.S covers all four CBO ops and every expected cbo.inval row."""
    _assert_cbo_pending_stores_coverage(_read_trace_text("cbo_pending_stores.S"))


def test_cbo_pending_stores_accepts_harmless_m_mode_edits() -> None:
    """Adding an unrelated M-mode nop (including tab whitespace) and valid load passes."""
    lines = _cbo_trace_lines()
    target = _find_section_line(lines, "# 1a. M-mode:", "0x04028793")
    mutated = (
        lines[:target]
        + [
            ".4byte 0x00000013 # nop",
            "\t.4byte\t0x00000013\t# tab-spaced nop",
            ".4byte 0x0002bc03 # ld x24, 0(x5)",
        ]
        + lines[target:]
    )
    _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    ("replacement", "expected_match"),
    (
        (
            "0x30019073",
            r"case 5f#0.*\(3, 3, 3\), expected \(0, 3, 3\)",
        ),  # csrw mstatus, x3 (x3=0x1800 -> MPP=M, runs in M-mode)
        (
            "0x3001a073",
            r"case 5f#0.*\(3, 3, 3\), expected \(0, 3, 3\)",
        ),  # csrs mstatus, x3 (x3=0x1800 -> MPP=M, runs in M-mode)
        (
            "0x300c9073",
            "cannot determine operand x25",
        ),  # csrw mstatus, x25 (loaded reg)
    ),
    ids=("csrw_mpp_m", "csrs_mpp_m", "csrw_unknown_reg"),
)
def test_cbo_pending_stores_privilege_guard_rejects_m_mode_regressions(
    replacement: str, expected_match: str
) -> None:
    """Mutating U-mode CBIE=11 setup to enter M-mode or use an unknown operand must fail."""
    lines = _cbo_trace_lines()
    csrc_line = _find_section_line(lines, "# 5f. U-mode ", "0x3001b073")
    mutated = list(lines)
    mutated[csrc_line] = f".4byte {replacement}"
    with pytest.raises(AssertionError, match=expected_match):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


def test_cbo_pending_stores_privilege_guard_handles_csrrwi_mstatus() -> None:
    """Csrrwi to mstatus clears MPP=0 (U-mode), catching a broken S-mode CBIE=11 entry."""
    lines = _cbo_trace_lines()
    csrs_line = _find_section_line(lines, "# 4c. S-mode ", "0x30022073")
    mutated = list(lines)
    mutated[csrs_line] = ".4byte 0x30005073 # csrrwi x0, mstatus, 0"
    with pytest.raises(
        AssertionError, match=r"instruction fetch fault at pc=0x100 \(priv=0\)"
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


def test_cbo_pending_stores_guard_rejects_unmodeled_mop_reg_write() -> None:
    """Inserting mop.r.0 x15, x0 before csrw senvcfg, x15 must fail rather than keep stale x15."""
    lines = _cbo_trace_lines()
    csrc_line = _find_section_line(lines, "# 5f. U-mode ", "0x3001b073")
    mutated = (
        lines[: csrc_line + 1]
        + [
            ".4byte 0x81c047f3 # mop.r.0 x15, x0",
            ".4byte 0x10a79073 # csrw senvcfg, x15",
        ]
        + lines[csrc_line + 1 :]
    )
    with pytest.raises(AssertionError, match="unmodeled instruction"):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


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
    lines = _cbo_trace_lines()
    mret_line = _find_section_line(lines, section_prefix, "0x30200073")
    mutated = (
        lines[: mret_line + 1]
        + [".4byte 0x30002073 # csrrs x0, mstatus, x0"]
        + lines[mret_line + 1 :]
    )
    with pytest.raises(
        AssertionError, match=f"CSR 0x300 access traps from priv={expected_priv}"
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    "directive",
    (
        ".2byte 0x9002 # c.ebreak",
        ".word 0x00000073",
        ".half 0x9002",
        ".insn 4, 0x00000073",
    ),
    ids=("2byte_c_ebreak", "word_ecall", "half_c_ebreak", "insn_ecall"),
)
def test_cbo_pending_stores_guard_rejects_unsupported_directives(
    directive: str,
) -> None:
    """Inserting raw .2byte/.word/.half/.insn directives after U-mode mret must fail."""
    lines = _cbo_trace_lines()
    mret_line = _find_section_line(lines, "# 5f. U-mode ", "0x30200073")
    mutated = lines[: mret_line + 1] + [directive] + lines[mret_line + 1 :]
    with pytest.raises(AssertionError, match="unsupported trace line"):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    "bad_line",
    (
        ".4byte 0x30200073 # mret\r.4byte 0x00000073",
        ".4byte 0x30200073 # mret\x0b",
        ".4byte 0x30200073 # mret\x0c",
    ),
    ids=("bare_cr_hiding_ecall", "vertical_tab", "form_feed"),
)
def test_cbo_pending_stores_guard_rejects_control_chars(bad_line: str) -> None:
    """Control characters (CR/VT/FF) must fail rather than split differently from QCVEngine."""
    lines = _cbo_trace_lines()
    mret_line = _find_section_line(lines, "# 5f. U-mode ", "0x30200073")
    mutated = list(lines)
    mutated[mret_line] = bad_line
    with pytest.raises(AssertionError, match="control character in trace line"):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    ("inserted_lines", "expected_match"),
    (
        (
            [".4byte 0x00000073 # ecall"],
            r"case 5f#1.*\(3, 3, 3\), expected \(0, 3, 3\)",
        ),
        (
            [
                ".4byte 0x00000073 # ecall",
                ".4byte 0x10a85073 # csrrwi x0, senvcfg, 16 (CBIE=01)",
                ".4byte 0x30200073 # mret",
            ],
            r"case 5f#1.*\(0, 3, 1\), expected \(0, 3, 3\)",
        ),
    ),
    ids=("ecall_before_second_u_inval", "ecall_csrrwi_mret_cbie01"),
)
def test_cbo_pending_stores_guard_rejects_second_u_inval_regression(
    inserted_lines: list[str], expected_match: str
) -> None:
    """A passing first U-mode invalidate must not mask a regressed second invalidate."""
    lines = _cbo_trace_lines()
    inval2_line = _find_section_line(lines, "# 5f. U-mode ", "0x0009a00f")
    mutated = lines[:inval2_line] + inserted_lines + lines[inval2_line:]
    with pytest.raises(AssertionError, match=expected_match):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


def test_cbo_pending_stores_guard_rejects_retargeted_inval_line() -> None:
    """Retargeting U-mode cbo.inval away from the pending-store line 0x80006040 must fail."""
    lines = _cbo_trace_lines()
    addi_line = _find_section_line(lines, "# 5f. U-mode ", "0x05758913")
    inval2_line = _find_section_line(lines, "# 5f. U-mode ", "0x0009a00f")
    mutated = list(lines)
    mutated[addi_line] = ".4byte 0x40058913 # addi x18, x11, 1024 (line 0x80006400)"
    mutated[inval2_line] = ".4byte 0x0009200f # cbo.inval (x18)"
    with pytest.raises(
        AssertionError,
        match=r"case 5f#0.*0x80006400 without an undrained cached-DDR same-line store",
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


def test_cbo_pending_stores_guard_rejects_drain_before_inval() -> None:
    """Inserting a fence between the delayed store and cbo.inval drains the store and must fail."""
    lines = _cbo_trace_lines()
    inval1_line = _find_section_line(lines, "# 5f. U-mode ", "0x0009200f")
    mutated = (
        lines[:inval1_line]
        + [".4byte 0x0ff0000f # fence iorw, iorw"]
        + lines[inval1_line:]
    )
    with pytest.raises(
        AssertionError,
        match=r"case 5f#0.*0x80006040 without an undrained cached-DDR same-line store",
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    ("orig_word", "replacement", "case_id"),
    (
        ("0x01483423", ".4byte 0x0544b423 # sd x20, 72(x9) (VA_NC)", "4c#0"),
        ("0x01483423", ".4byte 0x05453423 # sd x20, 72(x10) (VA_IO)", "4c#0"),
        ("0x01683823", ".4byte 0x0564b823 # sd x22, 80(x9) (VA_NC)", "4c#1"),
    ),
    ids=("edit_a_4c0_va_nc", "edit_a_4c0_va_io", "edit_a_4c1_va_nc"),
)
def test_cbo_pending_stores_guard_rejects_uncached_pbmt_store(
    orig_word: str, replacement: str, case_id: str
) -> None:
    """Replacing a cached-DDR store with a precise Svpbmt NC/IO store must fail."""
    lines = _cbo_trace_lines()
    # In section 4c, 0x01683823 appears twice (setup write X before cbo.clean, and
    # delayed store X before cbo.inval); mutate the store right before cbo.inval.
    start = next(i for i, line in enumerate(lines) if line.startswith("# 4c. S-mode "))
    matches = [
        i
        for i in range(start + 1, len(lines))
        if lines[i].lstrip().startswith(f".4byte {orig_word}")
        and not any(
            _SECTION_RE.match(lines[j].lstrip()) for j in range(start + 1, i + 1)
        )
    ]
    assert matches
    mutated = list(lines)
    mutated[matches[-1]] = replacement
    with pytest.raises(
        AssertionError,
        match=rf"case {case_id}.*without an undrained cached-DDR same-line store",
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    ("section_prefix", "inval_word", "case_id"),
    (
        ("# 4c. S-mode ", "0x0009200f", "4c#0"),
        ("# 4c. S-mode ", "0x0008200f", "4c#1"),
        ("# 3a. M-mode:", "0x0007a00f", "3a#0"),
    ),
    ids=("bram_store_before_4c0", "bram_store_before_4c1", "bram_store_before_3a0"),
)
def test_cbo_pending_stores_guard_rejects_intervening_bram_store(
    section_prefix: str, inval_word: str, case_id: str
) -> None:
    """Inserting a precise low-BRAM store before cbo.inval drains older cached stores and must fail."""
    lines = _cbo_trace_lines()
    inval_line = _find_section_line(lines, section_prefix, inval_word)
    mutated = (
        lines[:inval_line]
        + [".4byte 0x0186b023 # sd x24, 0(x13) (precise low-BRAM store)"]
        + lines[inval_line:]
    )
    with pytest.raises(
        AssertionError,
        match=rf"case {case_id}.*without an undrained cached-DDR same-line store",
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


def test_cbo_pending_stores_guard_rejects_move_to_low_bram() -> None:
    """Moving both 4c#0's store and cbo.inval to low BRAM must fail."""
    lines = _cbo_trace_lines()
    sd_line = _find_section_line(lines, "# 4c. S-mode ", "0x01483423")
    inval_line = _find_section_line(lines, "# 4c. S-mode ", "0x0009200f")
    mutated = list(lines)
    mutated[sd_line] = ".4byte 0x0146b423 # sd x20, 8(x13) (low BRAM)"
    mutated[inval_line] = ".4byte 0x0006a00f # cbo.inval (x13) (low BRAM)"
    with pytest.raises(AssertionError, match=r"case 4c#0.*must target cached DDR"):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    "mode",
    (
        "nops",
        "smaller_dividend_fast_exit",
        "leading_zero_skip",
        "unit_divisor_fast_exit",
        "pow2_divisor_fast_exit",
        "memo_hit_repeat",
    ),
)
def test_cbo_pending_stores_guard_rejects_short_divu_delay(mode: str) -> None:
    """Removing or shortening 5f#0's divu chain via any divider fast path or memo must fail."""
    lines = _cbo_trace_lines()
    first_divu = _find_section_line(lines, "# 5f. U-mode ", "0x022fdfb3")
    for k in range(5):
        assert lines[first_divu + k].lstrip().startswith(".4byte 0x022fdfb3")
    mutated = list(lines)
    if mode == "nops":
        for k in range(5):
            mutated[first_divu + k] = ".4byte 0x00000013 # nop"
    elif mode == "smaller_dividend_fast_exit":
        for k in range(5):
            mutated[first_divu + k] = ".4byte 0x02205fb3 # divu x31, x0, x2 (0 < 3)"
    elif mode == "leading_zero_skip":
        mutated.insert(
            first_divu, ".4byte 0x00f00f93 # addi x31, x0, 15 (small quotient)"
        )
    elif mode == "unit_divisor_fast_exit":
        # Reproduces the legacy /1 chain: x2=1 triggers 2-cycle unit-divisor exit (0 RUN).
        mutated.insert(first_divu, ".4byte 0x00100113 # addi x2, x0, 1")
    elif mode == "pow2_divisor_fast_exit":
        # Power-of-two divisor triggers 3-cycle ALIGN exit (0 RUN).
        mutated.insert(first_divu, ".4byte 0x00400113 # addi x2, x0, 4")
    else:
        # Restoring x31 = -1 before each divide causes steps 2..5 to hit the
        # single-entry memo cache (only 21 RUN steps total, below the 80 floor).
        repeated: list[str] = []
        for _ in range(5):
            repeated.append(".4byte 0xfff00f93 # addi x31, x0, -1")
            repeated.append(".4byte 0x022fdfb3 # divu x31, x31, x2")
        mutated[first_divu : first_divu + 5] = repeated
    with pytest.raises(
        AssertionError, match=r"case 5f#0.*without a delayed same-line store"
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


@pytest.mark.parametrize(
    ("section_prefix", "inval_word", "inserted_lines", "case_id"),
    (
        (
            "# 4c. S-mode ",
            "0x0009200f",
            [
                ".4byte 0x01582423 # sw x21, 8(x16)",
                ".4byte 0x00883c83 # ld x25, 8(x16)",
            ],
            "4c#0",
        ),
        (
            "# 5f. U-mode ",
            "0x0009200f",
            [
                ".4byte 0x0159ac23 # sw x21, 24(x19)",
                ".4byte 0x0189bc83 # ld x25, 24(x19)",
            ],
            "5f#0",
        ),
        (
            "# 3a. M-mode:",
            "0x0007a00f",
            [
                ".4byte 0x0157a423 # sw x21, 8(x15)",
                ".4byte 0x0087bc83 # ld x25, 8(x15)",
            ],
            "3a#0",
        ),
    ),
    ids=("before_4c0", "before_5f0", "before_3a0"),
)
def test_cbo_pending_stores_guard_rejects_narrow_store_wider_load_drain(
    section_prefix: str, inval_word: str, inserted_lines: list[str], case_id: str
) -> None:
    """Inserting a narrow store plus wider overlapping load before cbo.inval drains SQ and must fail."""
    lines = _cbo_trace_lines()
    inval_line = _find_section_line(lines, section_prefix, inval_word)
    mutated = lines[:inval_line] + inserted_lines + lines[inval_line:]
    with pytest.raises(
        AssertionError,
        match=rf"case {case_id}.*without an undrained cached-DDR same-line store",
    ):
        _assert_cbo_pending_stores_coverage("\n".join(mutated) + "\n")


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
            listeners[side].settimeout(testrig.DII_TEST_TIMEOUT_S)
            with listeners[side].accept()[0] as peer:
                peer.settimeout(testrig.DII_TEST_TIMEOUT_S)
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
        testrig.TraceMonitor(
            name, listener.getsockname()[1], testrig.DII_TEST_TIMEOUT_S
        )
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
            timeout=testrig.DII_TEST_TIMEOUT_S,
            check=False,
        )
    finally:
        for monitor in monitors:
            monitor.close()
        for listener, worker in zip(listeners, workers, strict=True):
            listener.close()
            worker.join(timeout=testrig.DII_TEST_TIMEOUT_S)
    assert not errors
    assert all(not monitor.errors for monitor in monitors)
    assert (result.returncode == 0) == expect_pass, result.stdout + result.stderr
