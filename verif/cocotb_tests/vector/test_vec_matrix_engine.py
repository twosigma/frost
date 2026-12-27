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

"""Integration test for Zvvm integer matrix multiply inside vec_engine.

Verifies matrix ops through real vec_vrf + rf_rdata_q interleaved with normal
vector integer ALU and multi-cycle vec_int_exec ops when FROST_VECTOR_ZVVM_INT=1,
and verifies unsupported-instruction trap / zero VRF side effect when off.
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
from models.zvvm_ref import int_gemm, matrix_dispatch_illegal, matrix_word  # noqa: E402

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
    rd_mask: int = 0,
    expect_unsupported: bool = False,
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
    dut.i_rd_mask.value = rd_mask
    await FallingEdge(dut.i_clk)
    dut.i_valid.value = 0

    if expect_unsupported:
        assert int(dut.o_idle.value) == 1
        return

    assert int(dut.o_idle.value) == 0, f"insn {insn:#010x} not accepted"
    for _ in range(400):
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        assert int(dut.o_unsupported.value) == 0, f"unsupported {insn:#010x}"
        assert int(dut.o_flags_valid.value) == 0
        if int(dut.o_idle.value):
            break
    else:
        raise AssertionError(f"insn {insn:#010x} did not finish within 400 clocks")
    await FallingEdge(dut.i_clk)


@cocotb.test()
async def vec_engine_matrix_integration(dut: Any) -> None:
    """Run interleaved matrix, ALU, and mul ops through real vec_engine + vec_vrf."""
    vlen = len(dut.o_xr_data)
    m_rows = vlen // 32
    zvvm_int = ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    ).integer

    start_clock_in_reset(dut, 2)
    for sig in (
        "i_valid",
        "i_insn",
        "i_vsew",
        "i_vlmul",
        "i_vl",
        "i_vstart",
        "i_rs1",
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
        # With FROST_VECTOR_ZVVM_INT=0, matrix encodings must report unsupported
        # without modifying any VRF register, while normal vadd.vv still executes.
        for op in ("vwmmacc.vv", "vqmmacc.vv", "v8wmmacc.vv"):
            insn = matrix_word(op, 0, m_rows, m_rows)
            dut.i_valid.value = 1
            dut.i_insn.value = insn
            dut.i_vsew.value = 2
            dut.i_vlmul.value = 0
            dut.i_vl.value = m_rows
            await FallingEdge(dut.i_clk)
            dut.i_valid.value = 0
            seen_unsup = False
            for _ in range(6):
                await RisingEdge(dut.i_clk)
                await ReadOnly()
                if int(dut.o_unsupported.value):
                    seen_unsup = True
                if seen_unsup and int(dut.o_idle.value):
                    break
            assert seen_unsup, f"{op} did not pulse o_unsupported with ZVVM_INT=0"
            await FallingEdge(dut.i_clk)
        got = await read_vrf(dut)
        assert got == model.regs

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
        got = await read_vrf(dut)
        assert got == model.regs
        return

    # With FROST_VECTOR_ZVVM_INT=1, run interleaved matrix + vadd + vmul ops.
    sequence = [
        ("vqmmacc.vv", 4, 0, 1, m_rows, 0, 0, m_rows, m_rows + 1),
        ("vwmmacc.vv", 2, 1, 2, m_rows - 1, 1, m_rows, 0, 2),
        ("v8wmmacc.vv", 8, 2, 4, m_rows, 2, 0, m_rows, m_rows),
        ("vqmmacc.vv", 4, 3, 8, 1, 3, 0, 8, 16),
        ("v8wmmacc.vv", 8, 0, 1, 0, 0, 0, m_rows, m_rows + 1),
        ("vwmmacc.vv", 2, 1, 2, 3, 3, 16, 0, 2),
    ]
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
                f"step {idx} ({op} lmul={lmul} n={n_cols} alt={altfmt}): "
                f"v{r} got {got[r]:#x} want {model.regs[r]:#x}"
            )
    dut._log.info(f"Passed vec_engine matrix integration at VLEN={vlen}")
