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

"""Standalone verification of vec_matrix_exec for Zvvm integer matrix multiply.

Sweeps vwmmacc.vv (int16), vqmmacc.vv (int8), and v8wmmacc.vv (int4) across
all four {altfmt_B, altfmt_A} signedness combinations, LMUL 1..8, N = 0..M
(including VL = 0 and partial tails), vs1 == vs2 aliasing, vd == v0, and
packed row borrows and boundary overflow wrap against models.zvvm_ref.int_gemm.
"""

import os
import random
import sys
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer

_VERIF_ROOT = str(Path(__file__).resolve().parents[2])
if _VERIF_ROOT not in sys.path:
    sys.path.insert(0, _VERIF_ROOT)

from models.zvvm_ref import int_gemm, matrix_dispatch_illegal, matrix_word  # noqa: E402

INT_OPS = (
    ("vwmmacc.vv", 2),
    ("vqmmacc.vv", 4),
    ("v8wmmacc.vv", 8),
)


def expected_cycles(w: int, lmul: int, n_cols: int) -> int:
    """Return exact cycles from i_valid posedge to o_idle return."""
    if n_cols == 0:
        return 2
    passes = lmul * (2 if w == 8 else 1)
    pass_len = max(4, n_cols)
    return 10 + (passes - 1) * pass_len + n_cols


def choose_registers(
    rng: random.Random,
    m_rows: int,
    lmul: int,
    *,
    vd_fixed: int | None = None,
    same_ab: bool = False,
) -> tuple[int, int, int]:
    """Choose legal aligned non-overlapping (vd, vs1, vs2) register bases."""
    c_regs = m_rows
    ab_regs = lmul
    vd_choices = [vd_fixed] if vd_fixed is not None else list(range(0, 32, c_regs))
    vd = rng.choice(vd_choices)
    c_set = set(range(vd, vd + c_regs))
    ab_choices = [
        base
        for base in range(0, 32, ab_regs)
        if not (c_set & set(range(base, base + ab_regs)))
    ]
    vs1 = rng.choice(ab_choices)
    vs2 = vs1 if same_ab else rng.choice(ab_choices)
    return vd, vs1, vs2


async def start_vrf_model(
    dut: Any,
) -> tuple[list[int], list[tuple[int, int]]]:
    """Reset DUT and attach a two-cycle pre-edge RBW VRF model."""
    vlen = len(dut.o_wdata)
    memory = [0] * 32
    writes: list[tuple[int, int]] = []

    async def memory_port() -> None:
        stage1 = 0
        while True:
            await FallingEdge(dut.i_clk)
            addresses = int(dut.o_raddr.value)
            reads = sum(
                memory[(addresses >> (5 * k)) & 31] << (vlen * k) for k in range(4)
            )
            we = int(dut.o_we.value)
            addr = int(dut.o_waddr.value)
            data = int(dut.o_wdata.value)
            enable = int(dut.o_wbe.value)
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            if we:
                writes.append((addr, enable))
                for byte in range(vlen // 8):
                    if (enable >> byte) & 1:
                        mask = 0xFF << (8 * byte)
                        memory[addr] = (memory[addr] & ~mask) | (data & mask)
            dut.i_rdata.value = stage1
            stage1 = reads

    Clock(dut.i_clk, 10, unit="ns").start()
    dut.i_rst.value = 1
    dut.i_valid.value = 0
    dut.i_insn.value = 0
    dut.i_lmul.value = 0
    dut.i_vl.value = 0
    dut.i_altfmt.value = 0
    dut.i_frm.value = 0
    dut.i_rdata.value = 0
    cocotb.start_soon(memory_port())
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)
    return memory, writes


def fill_pattern(rng: random.Random, vlen: int, mode: str) -> list[int]:
    """Generate 32 VRF registers for random or boundary arithmetic stress."""
    if mode == "random":
        return [rng.getrandbits(vlen) for _ in range(32)]
    words_per_reg = vlen // 32
    patterns = {
        "max_ff": 0xFFFFFFFF,
        "min_i8": 0x80808080,
        "min_i16": 0x80008000,
        "min_i4": 0x88888888,
        "max_pos_i8": 0x7F7F7F7F,
        "max_pos_i16": 0x7FFF7FFF,
        "alt_mix": 0xFF807F01,
    }
    w = patterns[mode]
    reg = sum(w << (32 * r) for r in range(words_per_reg))
    return [reg for _ in range(32)]


def row_limits(rows: int, w: int, altfmt: int, vd: int) -> list[int]:
    """Put adjacent rows at product limits and straddle a 32-bit carry."""
    bits = 32 // w
    mask = (1 << bits) - 1
    top = 1 << (bits - 1)
    # A negative low product borrows from the high product in every
    # packed multiply. Signed A puts opposite extrema in adjacent rows.
    if altfmt & 2:
        b = mask
        even, odd = (mask, mask) if altfmt & 1 else (-top, top - 1)
    else:
        b = -top
        even, odd = (mask, mask) if altfmt & 1 else (top - 1, -top)

    def repeat(value: int) -> int:
        return (value & mask) * (0xFFFFFFFF // mask)

    regs = [0] * 32
    for row in range(rows):
        a = odd if row & 1 else even
        shift = 32 * row
        regs[0] |= repeat(a) << shift
        regs[1] |= repeat(b) << shift
        # Seed C so adjacent columns finish at zero and all ones.
        for col in range(rows):
            regs[vd + col] |= ((-w * a * b - (col & 1)) & 0xFFFFFFFF) << shift
    return regs


@cocotb.test()
async def integer_matrix_sweep(dut: Any) -> None:
    """Verify exact arithmetic, latency, write masks, and tail preservation."""
    vlen = len(dut.o_wdata)
    m_rows = vlen // 32
    full_be = (1 << (vlen // 8)) - 1
    int_en = int(os.environ.get("FROST_MATRIX_INT_EN", "1"))
    memory, writes = await start_vrf_model(dut)

    if int_en == 0:
        assert int(dut.o_idle.value) == 1
        dut.i_valid.value = 1
        dut.i_insn.value = matrix_word("vqmmacc.vv", 0, 8, 12)
        dut.i_lmul.value = 0
        dut.i_vl.value = m_rows
        for _ in range(8):
            await FallingEdge(dut.i_clk)
            assert int(dut.o_idle.value) == 1
            assert int(dut.o_we.value) == 0
            assert int(dut.o_flags_valid.value) == 0
            assert int(dut.o_raddr.value) == 0
        dut.i_valid.value = 0
        return

    rng = random.Random(7091 + vlen)
    cases: list[tuple[str, int, int, int, int, int, int, int, str]] = []

    for op, w in INT_OPS:
        for altfmt in range(4):
            cases.append((op, w, altfmt, 0, 1, m_rows, 32 - m_rows, 0, "limits"))

    # Full systematic sweep: every op x altfmt x LMUL x N.
    for op, w in INT_OPS:
        for altfmt in range(4):
            for lmul_code, lmul in ((0, 1), (1, 2), (2, 4), (3, 8)):
                for n_cols in range(m_rows + 1):
                    vd, vs1, vs2 = choose_registers(rng, m_rows, lmul)
                    cases.append(
                        (op, w, altfmt, lmul_code, lmul, n_cols, vd, vs1, "random")
                    )

    # Every int4 shape in both outer C groups. Use distinct sources and
    # alternate high and low nibbles. At VLEN 512,m8 this uses all 32
    # registers, including the last column in each half of the file.
    for fmt in range(4):
        for code in range(4):
            lm = 1 << code
            for cols in range(m_rows + 1):
                for dst, src in ((0, 16), (32 - m_rows, 0)):
                    cases.append(
                        ("v8wmmacc.vv", 8, fmt, code, lm, cols, dst, src, "banks")
                    )

    # Directed corner cases: vd == v0, vs1 == vs2, overflow wrap extremes.
    for op, w in INT_OPS:
        for altfmt in range(4):
            for mode in (
                "max_ff",
                "min_i8",
                "min_i16",
                "min_i4",
                "max_pos_i8",
                "max_pos_i16",
                "alt_mix",
            ):
                cases.append((op, w, altfmt, 1, 2, m_rows, 0, m_rows, mode))
            # Explicit self-multiply A == B with vd == 0 and partial tail N = M - 1.
            cases.append((op, w, altfmt, 2, 4, m_rows - 1, 0, m_rows, "same_ab"))

    checked = 0
    for op, w, altfmt, lmul_code, lmul, n_cols, vd, vs1, mode in cases:
        same_ab = mode == "same_ab"
        if mode == "limits":
            vs2 = 1
            regs = row_limits(m_rows, w, altfmt, vd)
        elif same_ab:
            vs2 = vs1
            regs = fill_pattern(rng, vlen, "random")
        elif mode == "banks":
            vs2 = vs1 + lmul
            regs = fill_pattern(rng, vlen, "random")
            for offset in range(lmul):
                for base, word in ((vs1, 0x8F7E10C3), (vs2, 0x19FA78B5)):
                    regs[base + offset] = sum(
                        (word ^ (row << 8) ^ offset) << (32 * row)
                        for row in range(m_rows)
                    )
        elif mode == "random":
            _, vs1, vs2 = choose_registers(
                rng, m_rows, lmul, vd_fixed=vd, same_ab=False
            )
            regs = fill_pattern(rng, vlen, "random")
        else:
            vs2 = vs1 + lmul if (vs1 + 2 * lmul) <= 32 else vs1
            regs = fill_pattern(rng, vlen, mode)

        for r in range(32):
            memory[r] = regs[r]
        ref = regs.copy()
        vl = n_cols * lmul
        int_gemm(
            ref,
            vlen,
            lmul,
            w,
            vl,
            signed_a=(altfmt & 1) == 0,
            signed_b=(altfmt & 2) == 0,
            vs1=vs1,
            vs2=vs2,
            vd=vd,
            lam=1,
        )

        assert not matrix_dispatch_illegal(vlen, 0, 2, lmul_code, vd, vs1, vs2, 0)
        if mode == "limits":
            assert ref[vd:] == [0, (1 << vlen) - 1] * (m_rows // 2)
        insn = matrix_word(op, vd, vs1, vs2)
        writes.clear()
        assert int(dut.o_idle.value) == 1
        dut.i_valid.value = 1
        dut.i_insn.value = insn
        dut.i_lmul.value = lmul_code
        dut.i_vl.value = vl
        dut.i_altfmt.value = altfmt
        dut.i_frm.value = 0
        await FallingEdge(dut.i_clk)
        dut.i_valid.value = 0

        want_cycles = expected_cycles(w, lmul, n_cols)
        cycles = 1
        while True:
            assert int(dut.o_flags_valid.value) == 0
            assert int(dut.o_flags.value) == 0
            if int(dut.o_idle.value):
                break
            assert cycles < want_cycles + 5, (
                f"{op} vlen={vlen} lmul={lmul} n={n_cols} alt={altfmt}: "
                f"stuck busy at cycle {cycles} (expected {want_cycles})"
            )
            await FallingEdge(dut.i_clk)
            cycles += 1

        assert cycles == want_cycles, (
            f"{op} vlen={vlen} lmul={lmul} n={n_cols} alt={altfmt}: "
            f"cycles={cycles}, want {want_cycles}"
        )
        if n_cols == 0:
            assert not writes, f"VL=0 unexpectedly wrote VRF: {writes}"
        else:
            passes = lmul * (2 if w == 8 else 1)
            assert len(writes) == passes * n_cols, (
                f"write count {len(writes)} != {passes * n_cols}"
            )
            assert [addr for addr, _ in writes] == list(range(vd, vd + n_cols)) * passes
            for addr, be in writes:
                assert vd <= addr < vd + n_cols, (
                    f"write to v{addr} outside [{vd}, {vd + n_cols})"
                )
                assert be == full_be, f"partial write enable {be:#x}"

        for r in range(32):
            assert memory[r] == ref[r], (
                f"{op} vlen={vlen} lmul={lmul} n={n_cols} alt={altfmt} "
                f"vd={vd} vs1={vs1} vs2={vs2} mode={mode}: "
                f"v{r} got {memory[r]:#x} want {ref[r]:#x}"
            )
        checked += 1

    dut._log.info(f"Passed {checked} vec_matrix_exec cases at VLEN={vlen}")
