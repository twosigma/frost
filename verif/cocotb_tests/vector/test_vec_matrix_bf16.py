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

"""Standalone verification of vec_matrix_bf16_pair and BF16 vec_matrix_exec.

Verifies bit-exact equivalence against models.zvvm_ref.{bf16_two_sum_exact,
bf16_two_sum_rational, bf16_gemm} across:
  - All named BF16 corner vectors (including 0x7f00*0x0001 + 0xb881*0x3800,
    0x7f00*0x8001 + 0x4b00*0x1914, zero-loses-swap 0x7f00*0x8000 + 0x1f80*0xaea5,
    subnormal underflow/exact, overflow above/below 2^128, NaN, +/-inf,
    0*inf, inf-inf, exact cancellation).
  - Single-step RTO vs chained FMA divergence vector (0x4285a039) across all
    five IEEE rounding modes (RNE, RTZ, RDN, RUP, RMM).
  - C = -0.0 plus S = +0.0 is negative only with RDN.
  - No early exit after NaN (later 0*inf still raises NV).
  - Exact flag-free execution and VL = 0 (o_flags_valid stays 0).
  - Tail column sNaN / 0*inf isolation (tail undisturbed, zero flags).
  - LMUL 1, 2, 4, 8 and N = 0..M at VLEN 128/256/512, including ordered
    cancellation and rounding-mode capture for multi-register products.
  - Dual-enabled (INT_EN=1, BF16_EN=1) back-to-back integer and BF16 matrix ops.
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

from models.zvvm_ref import (  # noqa: E402
    matrix_dispatch_illegal,
    CNAN,
    INF,
    MAXF,
    NV,
    NX,
    OF,
    RDN,
    RMM,
    RNE,
    RTZ,
    RUP,
    UF,
    bf16_gemm,
    bf16_two_sum_exact,
    bf16_two_sum_rational,
    int_gemm,
    matrix_word,
)

from .test_vec_matrix_int import (  # noqa: E402
    choose_registers,
    expected_cycles as expected_int_cycles,
    start_vrf_model,
)

# Named corner vectors: (a0, b0, a1, b1, expected_bits, expected_flags)
NAMED_BF16_VECTORS: tuple[tuple[int, int, int, int, int, int], ...] = (
    # Both significand products are 255**2. The sum needs a carry bit.
    (0x3FFF, 0x3FFF, 0x3FFF, 0x3FFF, 0x40FE0100, 0),
    (0x7F7F, 0x7F7F, 0x7F7F, 0x7F7F, MAXF, OF | NX),
    # An eight-place alignment leaves 128*256 - 217*151 = 1.
    # Scale the residual to a normal, the smallest normal and a subnormal.
    (0x7F00, 0x0001, 0xBDD9, 0x3E17, 0x35000000, 0),
    (0x4A80, 0x0001, 0xA3D9, 0x2397, 0x00800000, 0),
    (0x3F00, 0x0001, 0x9DD9, 0x1E17, 0x00000001, 0),
    # Alignment-loss flag mandatory (sum exact in 24 bits, bits lost in right shift)
    (0x7F00, 0x8001, 0x4B00, 0x1914, 0xBC7FFFFF, NX),
    # Tight 17-guard counterexample (fails at g=16 even with keep_loss=True)
    (0x7F00, 0x0001, 0xB881, 0x3800, 0x3C7FFFFD, NX),
    # Additional 17-guard boundary vectors
    (0x0001, 0x7F00, 0x8001, 0x7601, 0x3C7FFFBF, NX),
    (0x0001, 0x7F00, 0x3F81, 0xB1E7, 0x3C7FFFF9, NX),
    # Zero-loses-swap (p0=0 with huge exponent, p1 nonzero with tiny exponent)
    (0x7F00, 0x8000, 0x1F80, 0xAEA5, 0x8EA50000, 0),
    (0x1F80, 0xAEA5, 0x7F00, 0x8000, 0x8EA50000, 0),
    # Tiny subnormal underflow (inexact -> UF | NX, bit 0 jammed)
    (0x0001, 0x0001, 0x0000, 0x0000, 0x00000001, UF | NX),
    (0x8001, 0x0001, 0x0000, 0x0000, 0x80000001, UF | NX),
    # Exact subnormal (no UF, no NX): 2^-133 * 2^-16 = 2^-149
    (0x0001, 0x3780, 0x0000, 0x0000, 0x00000001, 0),
    # Overflow boundary: 2^128 - 1 -> MAXF with NX only (no OF); 2^128 + 1 -> MAXF with OF|NX
    (0x5F80, 0x5F80, 0xBF80, 0x3F80, MAXF, NX),
    (0x5F80, 0x5F80, 0x3F80, 0x3F80, MAXF, OF | NX),
    (0xDF80, 0x5F80, 0xBF80, 0x3F80, 0x80000000 | MAXF, OF | NX),
    # Exact cancellation to +0.0 (including -0 + -0 -> +0.0 per RTO S rule)
    (0x3F80, 0x4000, 0xBF80, 0x4000, 0x00000000, 0),
    (0x8000, 0x3F80, 0x8000, 0x3F80, 0x00000000, 0),
    # Nonfinite rules: sNaN, qNaN, 0*inf, inf-inf, +inf+fin, -inf-inf
    (0x7F81, 0x3F80, 0x0000, 0x0000, CNAN, NV),
    (0x7FC0, 0x3F80, 0x0000, 0x0000, CNAN, 0),
    (0x7FC0, 0x3F80, 0x7F80, 0x0000, CNAN, NV),
    (0x7F80, 0x0000, 0x3F80, 0x3F80, CNAN, NV),
    (0x7F80, 0x3F80, 0xFF80, 0x3F80, CNAN, NV),
    (0x7F80, 0x3F80, 0x7F80, 0x3F80, INF, 0),
    (0xFF80, 0x3F80, 0xBF80, 0x4000, 0x80000000 | INF, 0),
    # Equal-exponent opposite sign where small_p > big_p (negated branch)
    (0x3F80, 0x3F80, 0xBFC0, 0x3F80, 0xBF000000, 0),
)

BF16_SPECIAL_POOL = (
    0x0000,
    0x8000,
    0x0001,
    0x8001,
    0x007F,
    0x807F,
    0x0080,
    0x8080,
    0x3780,
    0x3F80,
    0xBF80,
    0x4000,
    0x5F80,
    0xDF80,
    0x7F00,
    0xFF00,
    0x7F7F,
    0xFF7F,
    0x7F80,
    0xFF80,
    0x7F81,
    0x7FC0,
    0xFFC0,
)


def expected_bf16_cycles(lmul: int, n_cols: int) -> int:
    """Return exact cycles from i_valid posedge to o_idle return for vfwmmacc.vv."""
    if n_cols == 0:
        return 2
    pass_len = max(7, 2 * n_cols)
    issue_cycles = (lmul - 1) * pass_len + 2 * n_cols
    return issue_cycles + 16


def pack_bf16_word(lo: int, hi: int) -> int:
    """Pack two BF16 halfwords into one 32-bit VRF word."""
    return ((hi & 0xFFFF) << 16) | (lo & 0xFFFF)


def pack_words(words: list[int]) -> int:
    """Pack a list of 32-bit words into a VLEN-bit integer."""
    return sum((w & 0xFFFFFFFF) << (32 * i) for i, w in enumerate(words))


@cocotb.test()
async def bf16_pair_exhaustive_corners_and_random(dut: Any) -> None:
    """Verify vec_matrix_bf16_pair bit-exact against zvvm_ref over corners and random pairs."""
    Clock(dut.i_clk, 10, unit="ns").start()
    dut.i_a_lo.value = 0
    dut.i_a_hi.value = 0
    dut.i_b.value = 0
    await FallingEdge(dut.i_clk)

    rng = random.Random(20261225)
    stimuli: list[tuple[int, int, int, int, int, int]] = []

    # Drive all named vectors on both lo and hi rows (sharing b0, b1).
    for idx, (a0, b0, a1, b1, want_s, want_fl) in enumerate(NAMED_BF16_VECTORS):
        assert bf16_two_sum_exact(a0, b0, a1, b1) == (want_s, want_fl)
        rat = bf16_two_sum_rational(a0, b0, a1, b1)
        if rat is not None:
            assert rat == (want_s, want_fl)
        # Pair row lo = named vector, row hi = distinct extreme/random row sharing (b0, b1).
        hi_a0 = NAMED_BF16_VECTORS[(idx + 7) % len(NAMED_BF16_VECTORS)][0]
        hi_a1 = NAMED_BF16_VECTORS[(idx + 11) % len(NAMED_BF16_VECTORS)][2]
        stimuli.append((a0, a1, hi_a0, hi_a1, b0, b1))
        stimuli.append((hi_a0, hi_a1, a0, a1, b0, b1))

    # Special-value cross-product stress + close-exponent cancellation + random.
    for _ in range(400):
        b0 = rng.choice(BF16_SPECIAL_POOL)
        b1 = rng.choice(BF16_SPECIAL_POOL)
        a0_lo = rng.choice(BF16_SPECIAL_POOL)
        a1_lo = rng.choice(BF16_SPECIAL_POOL)
        a0_hi = rng.choice(BF16_SPECIAL_POOL)
        a1_hi = rng.choice(BF16_SPECIAL_POOL)
        stimuli.append((a0_lo, a1_lo, a0_hi, a1_hi, b0, b1))

    for _ in range(1000):
        b0 = rng.getrandbits(16)
        b1 = rng.getrandbits(16)
        a0_lo = rng.getrandbits(16)
        a1_lo = rng.getrandbits(16)
        a0_hi = rng.getrandbits(16)
        a1_hi = rng.getrandbits(16)
        stimuli.append((a0_lo, a1_lo, a0_hi, a1_hi, b0, b1))

    # Targeted close-exponent & d in [16..34] boundary stress.
    for _ in range(600):
        eb0 = rng.choice([0, 1, 2, 40, 127, 190, 254])
        ea0 = rng.choice([0, 1, 2, 60, 127, 190, 254])
        b0 = (rng.getrandbits(1) << 15) | (eb0 << 7) | rng.getrandbits(7)
        a0_lo = (rng.getrandbits(1) << 15) | (ea0 << 7) | rng.getrandbits(7)
        a0_hi = (rng.getrandbits(1) << 15) | (ea0 << 7) | rng.getrandbits(7)
        d_target = rng.randint(0, 36)
        e_sum1 = max(2, min(508, max(1, ea0) + max(1, eb0) - d_target))
        ea1 = max(0, min(254, e_sum1 // 2))
        eb1 = max(0, min(254, e_sum1 - max(1, ea1)))
        b1 = (rng.getrandbits(1) << 15) | (eb1 << 7) | rng.getrandbits(7)
        a1_lo = (rng.getrandbits(1) << 15) | (ea1 << 7) | rng.getrandbits(7)
        a1_hi = (rng.getrandbits(1) << 15) | (ea1 << 7) | rng.getrandbits(7)
        stimuli.append((a0_lo, a1_lo, a0_hi, a1_hi, b0, b1))

    # Latency is exactly 8 rising edges from t0 input to registered o_s_*/o_fl_* output.
    latency = 8
    expected_q: list[
        tuple[tuple[int, int, int, int, int, int], int, int, int, int]
    ] = []
    padded = [*stimuli, *([(0, 0, 0, 0, 0, 0)] * latency)]
    checked = 0
    for step, (a0_lo, a1_lo, a0_hi, a1_hi, b0, b1) in enumerate(padded):
        dut.i_a_lo.value = pack_bf16_word(a0_lo, a1_lo)
        dut.i_a_hi.value = pack_bf16_word(a0_hi, a1_hi)
        dut.i_b.value = pack_bf16_word(b0, b1)
        s_lo, fl_lo = bf16_two_sum_exact(a0_lo, b0, a1_lo, b1)
        s_hi, fl_hi = bf16_two_sum_exact(a0_hi, b0, a1_hi, b1)
        expected_q.append(
            ((a0_lo, a1_lo, a0_hi, a1_hi, b0, b1), s_lo, fl_lo, s_hi, fl_hi)
        )
        await RisingEdge(dut.i_clk)
        await Timer(1, unit="ns")
        if step >= latency - 1:
            inp, exp_s_lo, exp_fl_lo, exp_s_hi, exp_fl_hi = expected_q.pop(0)
            if checked < len(stimuli):
                got_s_lo = int(dut.o_s_lo.value)
                got_fl_lo = int(dut.o_fl_lo.value)
                got_s_hi = int(dut.o_s_hi.value)
                got_fl_hi = int(dut.o_fl_hi.value)
                assert (got_s_lo, got_fl_lo) == (exp_s_lo, exp_fl_lo), (
                    f"lo mismatch on {tuple(hex(x) for x in inp)}: "
                    f"got ({got_s_lo:#010x}, {got_fl_lo:#x}) "
                    f"want ({exp_s_lo:#010x}, {exp_fl_lo:#x})"
                )
                assert (got_s_hi, got_fl_hi) == (exp_s_hi, exp_fl_hi), (
                    f"hi mismatch on {tuple(hex(x) for x in inp)}: "
                    f"got ({got_s_hi:#010x}, {got_fl_hi:#x}) "
                    f"want ({exp_s_hi:#010x}, {exp_fl_hi:#x})"
                )
                checked += 1
        await FallingEdge(dut.i_clk)

    assert checked == len(stimuli)
    dut._log.info(f"Passed {checked} vec_matrix_bf16_pair cases ({2 * checked} lanes)")


async def run_bf16_exec_case(
    dut: Any,
    memory: list[int],
    writes: list[tuple[int, int]],
    *,
    vlen: int,
    lmul_code: int,
    n_cols: int,
    frm: int,
    vd: int,
    vs1: int,
    vs2: int,
    regs: list[int],
    label: str,
) -> int:
    """Run one vfwmmacc.vv on vec_matrix_exec and verify VRF, timing, wbe, and fflags."""
    m_rows = vlen // 32
    half_bytes = vlen // 16
    lo_be = (1 << half_bytes) - 1
    hi_be = lo_be << half_bytes
    lmul = 1 << lmul_code
    vl = n_cols * lmul

    for r in range(32):
        memory[r] = regs[r]
    ref = regs.copy()
    want_flags = bf16_gemm(ref, vlen, lmul, vl, frm, vs1, vs2, vd)

    assert not matrix_dispatch_illegal(vlen, 0, 2, lmul_code, vd, vs1, vs2, 0)
    insn = matrix_word("vfwmmacc.vv", vd, vs1, vs2)
    writes.clear()
    assert int(dut.o_idle.value) == 1
    dut.i_valid.value = 1
    dut.i_insn.value = insn
    dut.i_lmul.value = lmul_code
    dut.i_vl.value = vl
    dut.i_altfmt.value = 3
    dut.i_frm.value = frm
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0
    # The queue may present another entry while this product drains.
    dut.i_frm.value = RUP if frm == RNE else RNE

    want_cycles = expected_bf16_cycles(lmul, n_cols)
    cycles = 1
    flag_pulses: list[tuple[int, int, int]] = []
    while True:
        fv = int(dut.o_flags_valid.value)
        fl = int(dut.o_flags.value)
        idle = int(dut.o_idle.value)
        if fv:
            flag_pulses.append((cycles, fl, idle))
        if idle:
            break
        assert cycles < want_cycles + 5, (
            f"{label}: stuck busy at cycle {cycles} (want {want_cycles})"
        )
        await FallingEdge(dut.i_clk)
        cycles += 1

    assert cycles == want_cycles, f"{label}: cycles={cycles}, want {want_cycles}"
    if n_cols == 0:
        assert not writes, f"{label}: VL=0 wrote VRF: {writes}"
        assert not flag_pulses, f"{label}: VL=0 pulsed flags: {flag_pulses}"
    else:
        assert len(writes) == 2 * lmul * n_cols, (
            f"{label}: write count {len(writes)} != {2 * lmul * n_cols}"
        )
        for addr, be in writes:
            assert vd <= addr < vd + n_cols, f"{label}: write v{addr} out of bounds"
            assert be in (lo_be, hi_be), f"{label}: bad half-register wbe {be:#x}"
        if want_flags == 0:
            assert not flag_pulses, f"{label}: flag-free op pulsed flags {flag_pulses}"
        else:
            assert len(flag_pulses) == 1, (
                f"{label}: expected 1 flag pulse, got {flag_pulses}"
            )
            pulse_cycle, got_flags, pulse_idle = flag_pulses[0]
            assert pulse_cycle == want_cycles - 1, (
                f"{label}: flag pulse at cycle {pulse_cycle}, want {want_cycles - 1}"
            )
            assert pulse_idle == 0, f"{label}: o_idle must be 0 on flag pulse edge"
            assert got_flags == want_flags, (
                f"{label}: flags {got_flags:#x} != want {want_flags:#x}"
            )

    for r in range(32):
        assert memory[r] == ref[r], (
            f"{label} (vlen={vlen} m={m_rows} lmul={lmul} n={n_cols} frm={frm}): "
            f"v{r} got {memory[r]:#x} want {ref[r]:#x}"
        )
    return want_flags


@cocotb.test()
async def bf16_matrix_exec_sweep(dut: Any) -> None:
    """Verify vfwmmacc.vv across corners, rounding modes, LMUL, N, and dual INT+BF16."""
    vlen = len(dut.o_wdata)
    m_rows = vlen // 32
    int_en = int(os.environ.get("FROST_MATRIX_INT_EN", "0"))
    bf16_en = int(os.environ.get("FROST_MATRIX_BF16_EN", "1"))
    memory, writes = await start_vrf_model(dut)

    if bf16_en == 0 and int_en == 0:
        assert int(dut.o_idle.value) == 1
        dut.i_valid.value = 1
        dut.i_insn.value = matrix_word("vfwmmacc.vv", 0, m_rows, m_rows)
        dut.i_lmul.value = 0
        dut.i_vl.value = m_rows
        dut.i_altfmt.value = 3
        for _ in range(8):
            await FallingEdge(dut.i_clk)
            assert int(dut.o_idle.value) == 1
            assert int(dut.o_we.value) == 0
            assert int(dut.o_flags_valid.value) == 0
        dut.i_valid.value = 0
        return

    rng = random.Random(20261226 + vlen)
    checked = 0

    # Zvvm requires the result of increasing-register LMUL=1 steps. The
    # penultimate pair adds +/-1 to +/-2**24, exactly halfway to the next
    # FP32 number away from zero. The last pair cancels the original C.
    # Reversing those steps gives +/-1 and loses NX. Alternate signs across
    # rows and put signaling NaNs in the unused B and C columns.
    for lmul_code in (1, 2, 3):
        lmul = 1 << lmul_code
        regs = [0] * 32
        signs = [(row & 1) << 15 for row in range(m_rows)]
        regs[lmul - 2] = pack_words([s | 0x3F80 for s in signs])
        regs[lmul - 1] = pack_words([s ^ 0xCB80 for s in signs])
        for step in range(lmul):
            regs[8 + step] = pack_words([0x3F80] + [0x7F81] * (m_rows - 1))
        regs[16] = pack_words([(s << 16) | 0x4B800000 for s in signs])
        for col in range(1, m_rows):
            regs[16 + col] = pack_words([0x7F800001] * m_rows)
        for frm in (RNE, RTZ, RDN, RUP, RMM):
            label = f"ordered_cancel_m{lmul}_frm{frm}"
            fl = await run_bf16_exec_case(
                dut,
                memory,
                writes,
                vlen=vlen,
                lmul_code=lmul_code,
                n_cols=1,
                frm=frm,
                vd=16,
                vs1=0,
                vs2=8,
                regs=regs,
                label=label,
            )
            zero = 0x80000000 if frm == RDN else 0
            pos = 0x40000000 if frm in (RUP, RMM) else zero
            neg = 0xC0000000 if frm in (RDN, RMM) else zero
            assert memory[16] == pack_words([pos, neg] * (m_rows // 2)), label
            assert fl == NX, label
            checked += 1

    # 1. Single-step RTO vs chained FMA divergence counterexample (0x4285a039 under RNE)
    #    across all 5 rounding modes.
    for frm in (RNE, RTZ, RDN, RUP, RMM):
        regs = [0] * 32
        regs[m_rows] = pack_bf16_word(0x41C3, 0x3E3D)
        regs[m_rows + 1] = pack_bf16_word(0x4030, 0x3B01)
        regs[0] = 0xBE5FEB97
        fl = await run_bf16_exec_case(
            dut,
            memory,
            writes,
            vlen=vlen,
            lmul_code=0,
            n_cols=1,
            frm=frm,
            vd=0,
            vs1=m_rows,
            vs2=m_rows + 1,
            regs=regs,
            label=f"rto_vs_fma_frm{frm}",
        )
        if frm == RNE:
            assert (memory[0] & 0xFFFFFFFF) == 0x4285A039
            assert fl != 0
        checked += 1

    # 2. C = -0.0 with S = +0.0 across all 5 rounding modes (stays -0.0 iff RDN, 0 flags).
    for frm in (RNE, RTZ, RDN, RUP, RMM):
        regs = [0] * 32
        regs[m_rows] = pack_words([pack_bf16_word(0x3F80, 0xBF80)] * m_rows)
        regs[m_rows + 1] = pack_words([pack_bf16_word(0x4000, 0x4000)] * m_rows)
        regs[0] = pack_words([0x80000000] * m_rows)
        fl = await run_bf16_exec_case(
            dut,
            memory,
            writes,
            vlen=vlen,
            lmul_code=0,
            n_cols=1,
            frm=frm,
            vd=0,
            vs1=m_rows,
            vs2=m_rows + 1,
            regs=regs,
            label=f"neg_zero_frm{frm}",
        )
        assert fl == 0
        want_word = 0x80000000 if frm == RDN else 0x00000000
        assert (memory[0] & 0xFFFFFFFF) == want_word
        checked += 1

    # 3. Exact flag-free multi-step accumulation -> o_flags_valid MUST remain 0.
    regs = [0] * 32
    for s in range(2):
        regs[m_rows + s] = pack_words([pack_bf16_word(0x3F80, 0x4000)] * m_rows)
        regs[m_rows + 2 + s] = pack_words([pack_bf16_word(0x4000, 0x3F80)] * m_rows)
    for col in range(m_rows):
        regs[col] = pack_words([0x3F800000] * m_rows)
    fl = await run_bf16_exec_case(
        dut,
        memory,
        writes,
        vlen=vlen,
        lmul_code=1,
        n_cols=m_rows,
        frm=RNE,
        vd=0,
        vs1=m_rows,
        vs2=m_rows + 2,
        regs=regs,
        label="exact_flag_free",
    )
    assert fl == 0
    checked += 1

    # 4. No early exit after NaN: C starts as qNaN, step 0 is benign, step 1 has 0*inf -> NV!
    regs = [0] * 32
    regs[m_rows] = pack_words([pack_bf16_word(0x3F80, 0x3F80)] * m_rows)
    regs[m_rows + 2] = pack_words([pack_bf16_word(0x3F80, 0x3F80)] * m_rows)
    regs[m_rows + 1] = pack_words(
        [pack_bf16_word(0x3F80, 0x3F80)] * (m_rows - 1)
        + [pack_bf16_word(0x7F80, 0x0000)]
    )
    regs[m_rows + 3] = pack_words([pack_bf16_word(0x0000, 0x3F80)] * m_rows)
    regs[0] = pack_words([CNAN] * m_rows)
    fl = await run_bf16_exec_case(
        dut,
        memory,
        writes,
        vlen=vlen,
        lmul_code=1,
        n_cols=1,
        frm=RNE,
        vd=0,
        vs1=m_rows,
        vs2=m_rows + 2,
        regs=regs,
        label="nan_no_early_exit",
    )
    assert (fl & NV) != 0
    checked += 1

    # 5. Tail column sNaN / 0*inf isolation (active N = M - 1 exact, tail column M-1 has sNaN + 0*inf).
    regs = [0] * 32
    regs[m_rows] = pack_words([pack_bf16_word(0x3F80, 0x0000)] * m_rows)
    b_words = [pack_bf16_word(0x3F80, 0x0000)] * (m_rows - 1) + [
        pack_bf16_word(0x7F81, 0x7F80)
    ]
    regs[m_rows + 1] = pack_words(b_words)
    for col in range(m_rows - 1):
        regs[col] = pack_words([0x3F800000] * m_rows)
    regs[m_rows - 1] = pack_words([0x7F800001] * m_rows)  # sNaN in tail column
    fl = await run_bf16_exec_case(
        dut,
        memory,
        writes,
        vlen=vlen,
        lmul_code=0,
        n_cols=m_rows - 1,
        frm=RNE,
        vd=0,
        vs1=m_rows,
        vs2=m_rows + 1,
        regs=regs,
        label="tail_snan_isolated",
    )
    assert fl == 0
    checked += 1

    # 6. VL = 0 with sNaN / 0*inf in operands -> 0 writes, 0 flags, VRF untouched.
    regs = [pack_words([0x7F800001] * m_rows) for _ in range(32)]
    for r in range(4):
        regs[m_rows + r] = pack_words([pack_bf16_word(0x3F80, 0)] * m_rows)
        regs[m_rows + 4 + r] = pack_words([pack_bf16_word(0x7F81, 0x7F80)] * m_rows)
    fl = await run_bf16_exec_case(
        dut,
        memory,
        writes,
        vlen=vlen,
        lmul_code=2,
        n_cols=0,
        frm=RNE,
        vd=0,
        vs1=m_rows,
        vs2=m_rows + 4,
        regs=regs,
        label="vl0_snan_quiet",
    )
    assert fl == 0
    checked += 1

    # 7. Check each named BF16 vector in a selected row of one active column.
    for chunk_start in range(0, len(NAMED_BF16_VECTORS), m_rows):
        chunk = NAMED_BF16_VECTORS[chunk_start : chunk_start + m_rows]
        for idx, (a0, b0, a1, b1, _ws, _wf) in enumerate(chunk):
            regs = [0] * 32
            a_words = [pack_bf16_word(0x3F80, 0x0000)] * m_rows
            a_words[idx] = pack_bf16_word(a0, a1)
            b_words = [pack_bf16_word(b0, b1)] * m_rows
            regs[m_rows] = pack_words(a_words)
            regs[m_rows + 1] = pack_words(b_words)
            regs[0] = pack_words([0x00000000] * m_rows)
            await run_bf16_exec_case(
                dut,
                memory,
                writes,
                vlen=vlen,
                lmul_code=0,
                n_cols=1,
                frm=RNE,
                vd=0,
                vs1=m_rows,
                vs2=m_rows + 1,
                regs=regs,
                label=f"named_{chunk_start + idx}",
            )
            checked += 1

    # 8. Sweep LMUL 1..8, N = 0..M (including bubble padding N=1..3, zero-bubble N>=4, vs1==vs2, vd==0).
    for lmul_code, lmul in ((0, 1), (1, 2), (2, 4), (3, 8)):
        for n_cols in range(m_rows + 1):
            frm = (lmul_code + n_cols) % 5
            same_ab = n_cols % 3 == 0
            vd_fixed = 0 if (n_cols % 2 == 0) else None
            vd, vs1, vs2 = choose_registers(
                rng, m_rows, lmul, vd_fixed=vd_fixed, same_ab=same_ab
            )
            regs = [rng.getrandbits(vlen) for _ in range(32)]
            await run_bf16_exec_case(
                dut,
                memory,
                writes,
                vlen=vlen,
                lmul_code=lmul_code,
                n_cols=n_cols,
                frm=frm,
                vd=vd,
                vs1=vs1,
                vs2=vs2,
                regs=regs,
                label=f"sweep_lmul{lmul}_n{n_cols}",
            )
            checked += 1

    # 9. When INT_EN=1 and BF16_EN=1, verify interleaved integer and BF16 ops on same executor.
    if int_en == 1:
        full_be = (1 << (vlen // 8)) - 1
        for op, w, altfmt in (
            ("vwmmacc.vv", 2, 0),
            ("vqmmacc.vv", 4, 2),
            ("v8wmmacc.vv", 8, 3),
        ):
            regs = [rng.getrandbits(vlen) for _ in range(32)]
            for r in range(32):
                memory[r] = regs[r]
            ref = regs.copy()
            int_gemm(
                ref,
                vlen,
                2,
                w,
                2 * m_rows,
                signed_a=(altfmt & 1) == 0,
                signed_b=(altfmt & 2) == 0,
                vs1=m_rows,
                vs2=m_rows + 2,
                vd=0,
                lam=1,
            )
            writes.clear()
            dut.i_valid.value = 1
            dut.i_insn.value = matrix_word(op, 0, m_rows, m_rows + 2)
            dut.i_lmul.value = 1
            dut.i_vl.value = 2 * m_rows
            dut.i_altfmt.value = altfmt
            dut.i_frm.value = 0
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            want_c = expected_int_cycles(w, 2, m_rows)
            cyc = 1
            while True:
                assert int(dut.o_flags_valid.value) == 0
                assert int(dut.o_flags.value) == 0
                if int(dut.o_idle.value):
                    break
                await FallingEdge(dut.i_clk)
                cyc += 1
            assert cyc == want_c
            assert all(be == full_be for _, be in writes)
            assert memory == ref

            # Follow immediately with a BF16 op reusing updated VRF.
            await run_bf16_exec_case(
                dut,
                memory,
                writes,
                vlen=vlen,
                lmul_code=1,
                n_cols=m_rows,
                frm=RDN,
                vd=0,
                vs1=m_rows,
                vs2=m_rows + 2,
                regs=memory.copy(),
                label=f"dual_after_{op}",
            )
            checked += 2

    dut._log.info(
        f"Passed {checked} BF16 vec_matrix_exec cases at VLEN={vlen} INT_EN={int_en} BF16_EN={bf16_en}"
    )
