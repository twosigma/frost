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

"""Integration test for Zvvm integer and BF16 matrix multiply inside vec_engine.

Verifies matrix ops through real vec_vrf + rf_rdata_q interleaved with normal
vector integer ALU and multi-cycle vec_int_exec ops across all four
(FROST_VECTOR_ZVVM_INT, FROST_VECTOR_ZVVM_BF16) build combinations, including
FP32 rounding modes (i_frm), exact/inexact fflags pulse checking, and
unsupported-instruction traps when a datapath is disabled.
At VLEN 512, exercise full 16-column tiles with two disjoint m8 inputs.
"""

import os
import random
import sys
from pathlib import Path
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

_REPO_ROOT = str(Path(__file__).resolve().parents[3])
_VERIF_ROOT = str(Path(__file__).resolve().parents[2])
for _p in (_VERIF_ROOT, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fpga.common.zvvm import Profile as ZvvmProfile  # noqa: E402
from models.zvvm_ref import (  # noqa: E402
    matrix_dispatch_illegal,
    CNAN,
    NV,
    RDN,
    RMM,
    RNE,
    RTZ,
    RUP,
    bf16_gemm,
    int_gemm,
    matrix_word,
)

from .test_vec_engine import Model, start_clock_in_reset  # noqa: E402


async def load_vrf(dut: Any, regs: list[int], vlen: int) -> None:
    """Initialize all 32 VRF registers through vec_engine's external write port."""
    full_be = (1 << (vlen // 8)) - 1
    for r in range(32):
        dut.i_xw_en.value = 1
        dut.i_xw_addr.value = r
        dut.i_xw_data.value = regs[r]
        dut.i_xw_be.value = full_be
        await FallingEdge(dut.i_clk)
    dut.i_xw_en.value = 0


async def read_vrf(dut: Any) -> list[int]:
    """Read all 32 VRF registers through vec_engine's external read port."""
    out: list[int] = []
    for r in range(32):
        dut.i_xr_addr.value = r
        await FallingEdge(dut.i_clk)
        out.append(int(dut.o_xr_data.value))
    return out


async def issue_engine_op(
    dut: Any,
    *,
    insn: int,
    vsew: int,
    vlmul: int,
    vl: int,
    rs1: int = 0,
    frm: int = 0,
    rd_mask: int = 0,
    expect_flags: int = 0,
) -> None:
    """Issue one instruction in standalone non-split mode and wait for idle."""
    assert int(dut.o_idle.value) == 1
    dut.i_valid.value = 1
    dut.i_insn.value = insn
    dut.i_vsew.value = vsew
    dut.i_vlmul.value = vlmul
    dut.i_vl.value = vl
    dut.i_vstart.value = 0
    dut.i_rs1.value = rs1
    dut.i_frm.value = frm
    dut.i_rd_mask.value = rd_mask
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0

    assert int(dut.o_idle.value) == 0, f"insn {insn:#010x} not accepted"
    flag_pulses: list[tuple[int, int]] = []
    for _ in range(500):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_unsupported.value) == 0, f"unsupported {insn:#010x}"
        if int(dut.o_flags_valid.value):
            flag_pulses.append((int(dut.o_flags.value), int(dut.o_idle.value)))
        if int(dut.o_idle.value):
            break
    else:
        raise AssertionError(f"insn {insn:#010x} did not finish within 500 clocks")

    if expect_flags == 0:
        assert not flag_pulses, (
            f"insn {insn:#010x} unexpectedly pulsed flags: {flag_pulses}"
        )
    else:
        assert len(flag_pulses) == 1, (
            f"insn {insn:#010x} expected 1 flag pulse, got {flag_pulses}"
        )
        got_flags, pulse_idle = flag_pulses[0]
        assert pulse_idle == 0, f"insn {insn:#010x} pulsed flags while idle"
        assert got_flags == expect_flags, (
            f"insn {insn:#010x} flags {got_flags:#x} != expected {expect_flags:#x}"
        )
    await FallingEdge(dut.i_clk)


async def check_unsupported_matrix(dut: Any, op: str, m_rows: int) -> None:
    """Verify a disabled matrix op pulses o_unsupported and returns idle."""
    insn = matrix_word(op, 0, m_rows, m_rows)
    dut.i_valid.value = 1
    dut.i_insn.value = insn
    dut.i_vsew.value = 2
    dut.i_vlmul.value = 0
    dut.i_vl.value = m_rows
    dut.i_rs1.value = 3
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0
    seen_unsup = False
    for _ in range(6):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_flags_valid.value) == 0
        if int(dut.o_unsupported.value):
            seen_unsup = True
        if seen_unsup and int(dut.o_idle.value):
            break
    assert seen_unsup, f"{op} did not pulse o_unsupported while disabled"
    await FallingEdge(dut.i_clk)


@cocotb.test()
async def vec_engine_matrix_integration(dut: Any) -> None:
    """Run interleaved matrix, ALU, and mul ops through real vec_engine + vec_vrf."""
    vlen = len(dut.o_xr_data)
    m_rows = vlen // 32
    prof = ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    )
    zvvm_int = prof.integer
    zvvm_bf16 = prof.bf16

    start_clock_in_reset(dut, 2)
    for sig in (
        "i_valid",
        "i_insn",
        "i_vsew",
        "i_vlmul",
        "i_vl",
        "i_vstart",
        "i_rs1",
        "i_frm",
        "i_rd_mask",
        "i_xr_addr",
        "i_xw_en",
        "i_xw_addr",
        "i_xw_data",
        "i_xw_be",
    ):
        getattr(dut, sig).value = 0
    for _ in range(3):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await FallingEdge(dut.i_clk)

    rng = random.Random(8123 + vlen)
    model = Model(vlen)
    model.regs = [rng.getrandbits(vlen) for _ in range(32)]
    await load_vrf(dut, model.regs, vlen)

    if not zvvm_int:
        for op in ("vwmmacc.vv", "vqmmacc.vv", "v8wmmacc.vv"):
            await check_unsupported_matrix(dut, op, m_rows)
        assert await read_vrf(dut) == model.regs

    if not zvvm_bf16:
        await check_unsupported_matrix(dut, "vfwmmacc.vv", m_rows)
        assert await read_vrf(dut) == model.regs

    if not zvvm_int and not zvvm_bf16:
        vadd_insn = (
            (0x00 << 26)
            | (1 << 25)
            | (2 << 20)
            | (1 << 15)
            | (0 << 12)
            | (3 << 7)
            | 0x57
        )
        model.execute("add", "vv", 32, m_rows, 0, 1, 3, 1, 2, 0)
        await issue_engine_op(
            dut, insn=vadd_insn, vsew=2, vlmul=0, vl=m_rows, rd_mask=(1 << 1) | (1 << 2)
        )
        assert await read_vrf(dut) == model.regs
        return

    if zvvm_int:
        # Run interleaved integer matrix + vadd + vmul ops.
        # C occupies v0 through v(m_rows-1) even for a single column.
        a_m8 = max(8, m_rows)
        sequence = [
            ("vqmmacc.vv", 4, 0, 1, m_rows, 0, 0, m_rows, m_rows + 1),
            ("vwmmacc.vv", 2, 1, 2, m_rows - 1, 1, m_rows, 0, 2),
            ("v8wmmacc.vv", 8, 2, 4, m_rows, 2, 0, m_rows, m_rows),
            ("vqmmacc.vv", 4, 3, 8, 1, 3, 0, a_m8, a_m8 + 8),
            ("v8wmmacc.vv", 8, 0, 1, 0, 0, 0, m_rows, m_rows + 1),
            ("vwmmacc.vv", 2, 1, 2, 3, 3, 16, 0, 2),
        ]
        if vlen == 512:
            sequence.append(("vqmmacc.vv", 4, 3, 8, m_rows, 0, 16, 0, 8))
        for idx, (op, w, lmul_code, lmul, n_cols, altfmt, vd, vs1, vs2) in enumerate(
            sequence
        ):
            vl = n_cols * lmul
            assert not matrix_dispatch_illegal(vlen, 0, 2, lmul_code, vd, vs1, vs2, 0)
            insn = matrix_word(op, vd, vs1, vs2)
            int_gemm(
                model.regs,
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
            await issue_engine_op(
                dut,
                insn=insn,
                vsew=2,
                vlmul=lmul_code,
                vl=vl,
                rs1=altfmt,
                expect_flags=0,
            )

            # Interleave a standard vadd.vv reading the newly written C column vd.
            dst = (vd + m_rows) % 32
            src_b = (dst + 1) % 32
            vadd = (
                (0x00 << 26)
                | (1 << 25)
                | (vd << 20)
                | (src_b << 15)
                | (0 << 12)
                | (dst << 7)
                | 0x57
            )
            model.execute("add", "vv", 32, m_rows, 0, 1, dst, src_b, vd, 0)
            await issue_engine_op(
                dut,
                insn=vadd,
                vsew=2,
                vlmul=0,
                vl=m_rows,
                rd_mask=(1 << vd) | (1 << src_b),
            )

            # Interleave a multi-cycle vmul.vv (shares aux_idle with vec_matrix_exec).
            mul_dst = (dst + 2) % 32
            vmul = (
                (0x25 << 26)
                | (1 << 25)
                | (vd << 20)
                | (src_b << 15)
                | (2 << 12)
                | (mul_dst << 7)
                | 0x57
            )
            for e in range(m_rows):
                a = model.elem(vd, e, 32)
                b = model.elem(src_b, e, 32)
                model.set_elem(mul_dst, e, 32, (a * b) & 0xFFFFFFFF)
            await issue_engine_op(
                dut,
                insn=vmul,
                vsew=2,
                vlmul=0,
                vl=m_rows,
                rd_mask=(1 << vd) | (1 << src_b),
            )

            got = await read_vrf(dut)
            for r in range(32):
                assert got[r] == model.regs[r], (
                    f"int step {idx} ({op} lmul={lmul} n={n_cols} alt={altfmt}): "
                    f"v{r} got {got[r]:#x} want {model.regs[r]:#x}"
                )

    if zvvm_bf16:
        # Directed exact flag-free check: 1.0*2.0 + 2.0*1.0 + 1.0 = 5.0 (0 flags).
        exact_a = sum(((0x4000 << 16) | 0x3F80) << (32 * r) for r in range(m_rows))
        exact_c = sum(0x3F800000 << (32 * r) for r in range(m_rows))
        model.regs[m_rows] = exact_a
        model.regs[m_rows + 1] = sum(0x3F804000 << (32 * r) for r in range(m_rows))
        assert not matrix_dispatch_illegal(vlen, 0, 2, 0, 0, m_rows, m_rows + 1, 0)
        for c in range(m_rows):
            model.regs[c] = exact_c
        await load_vrf(dut, model.regs, vlen)
        want_fl = bf16_gemm(model.regs, vlen, 1, m_rows, RNE, m_rows, m_rows + 1, 0)
        assert want_fl == 0 and (model.regs[0] & 0xFFFFFFFF) == 0x40A00000
        await issue_engine_op(
            dut,
            insn=matrix_word("vfwmmacc.vv", 0, m_rows, m_rows + 1),
            vsew=2,
            vlmul=0,
            vl=m_rows,
            rs1=3,
            frm=RNE,
            expect_flags=0,
        )
        assert await read_vrf(dut) == model.regs

        # Directed RTO-vs-chained-FMA + tight 17-guard + NaN-no-early-exit + random across all 5 frms.
        model.regs = [rng.getrandbits(vlen) for _ in range(32)]
        model.regs[m_rows] = (0x3E3D << 16) | 0x41C3
        model.regs[m_rows + 1] = (0x3B01 << 16) | 0x4030
        model.regs[0] = 0xBE5FEB97
        await load_vrf(dut, model.regs, vlen)

        bf16_seq = [
            (0, 1, 1, RNE, 0, m_rows, m_rows + 1),
            (1, 2, m_rows - 1, RTZ, m_rows, 0, 2),
            (2, 4, m_rows, RDN, 0, m_rows, m_rows),
            (1, 2, 2, RUP, 16, 0, 2),
            (0, 1, 0, RMM, 0, m_rows, m_rows + 1),
            (0, 1, m_rows, RMM, 0, m_rows, m_rows + 1),
        ]
        if vlen == 512:
            bf16_seq.append((3, 8, m_rows, RNE, 16, 0, 8))
        for idx, (lmul_code, lmul, n_cols, frm, vd, vs1, vs2) in enumerate(bf16_seq):
            vl = n_cols * lmul
            assert not matrix_dispatch_illegal(vlen, 0, 2, lmul_code, vd, vs1, vs2, 0)
            want_fl = bf16_gemm(model.regs, vlen, lmul, vl, frm, vs1, vs2, vd)
            await issue_engine_op(
                dut,
                insn=matrix_word("vfwmmacc.vv", vd, vs1, vs2),
                vsew=2,
                vlmul=lmul_code,
                vl=vl,
                rs1=3,
                frm=frm,
                expect_flags=want_fl,
            )
            if idx == 0:
                assert (model.regs[0] & 0xFFFFFFFF) == 0x4285A039

            # Interleave vadd.vv reading newly written C column vd.
            dst = (vd + m_rows) % 32
            src_b = (dst + 1) % 32
            vadd = (
                (0x00 << 26)
                | (1 << 25)
                | (vd << 20)
                | (src_b << 15)
                | (0 << 12)
                | (dst << 7)
                | 0x57
            )
            model.execute("add", "vv", 32, m_rows, 0, 1, dst, src_b, vd, 0)
            await issue_engine_op(
                dut,
                insn=vadd,
                vsew=2,
                vlmul=0,
                vl=m_rows,
                rd_mask=(1 << vd) | (1 << src_b),
                expect_flags=0,
            )

            got = await read_vrf(dut)
            for r in range(32):
                assert got[r] == model.regs[r], (
                    f"bf16 step {idx} (lmul={lmul} n={n_cols} frm={frm}): "
                    f"v{r} got {got[r]:#x} want {model.regs[r]:#x}"
                )

        # Verify 0*inf raises NV even when C starts as qNaN.
        model.regs[0] = sum(CNAN << (32 * r) for r in range(m_rows))
        model.regs[m_rows] = 0x7F80
        model.regs[m_rows + 1] = 0x0000
        await load_vrf(dut, model.regs, vlen)
        want_fl = bf16_gemm(model.regs, vlen, 1, 1, RNE, m_rows, m_rows + 1, 0)
        assert (want_fl & NV) != 0
        await issue_engine_op(
            dut,
            insn=matrix_word("vfwmmacc.vv", 0, m_rows, m_rows + 1),
            vsew=2,
            vlmul=0,
            vl=1,
            rs1=3,
            frm=RNE,
            expect_flags=want_fl,
        )
        assert await read_vrf(dut) == model.regs

    dut._log.info(
        f"Passed vec_engine matrix integration at VLEN={vlen} int={int(zvvm_int)} bf16={int(zvvm_bf16)}"
    )
