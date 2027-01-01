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

"""Integration test for Zvvm integer and BF16 matrix multiply inside vec_unit.

Exercises ROB head service (group_fast and X_WAIT), i_altfmt capture into
o_vtox_complete.value / VIQ scalar slot, BF16 i_altfmt != 2'b11 head traps,
VL divisibility and vstart != 0 head traps, VL = 0 no-op, i_frm propagation
through VIQ to vec_engine, o_fp_flags_valid / o_fp_flags pulsing with
o_csr_pending[1] held high (and suppressed on exact / VL = 0 ops), and full
EMUL_C C-tile reservation hazard against an immediately following off-head
vmv.x.s on the highest C column register across VLEN 128, 256 and 512.
"""

import os
import random
import sys
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, Timer

_REPO_ROOT = str(Path(__file__).resolve().parents[3])
_VERIF_ROOT = str(Path(__file__).resolve().parents[2])
for _p in (_VERIF_ROOT, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fpga.common.zvvm import Profile as ZvvmProfile  # noqa: E402
from models.zvvm_ref import (  # noqa: E402
    matrix_dispatch_illegal,
    RDN,
    RMM,
    RNE,
    RTZ,
    RUP,
    TileWalk,
    bf16_gemm,
    int_gemm,
    matrix_word,
    tile_word,
)

from .test_vec_unit_offhead import (  # noqa: E402
    MASK64,
    ROB_DEPTH,
    enc_vle32,
    enc_vmv_vx,
    enc_vmv_xs,
    enc_vse32,
    make_vtype,
    unpack_fu_complete,
)


def make_word_pattern(vlen: int, word: int) -> int:
    """Replicate a 32-bit word across a VLEN-bit register."""
    w = word & 0xFFFFFFFF
    return sum(w << (32 * r) for r in range(vlen // 32))


class MatrixUnitBench:
    """Cycle-accurate driver for standalone vec_unit matrix tests."""

    def __init__(self, dut: Any) -> None:
        """Attach to the vec_unit DUT and initialize default port values."""
        self.dut = dut
        self.vlen = len(dut.u_engine.o_xr_data)
        self.m_rows = self.vlen // 32
        self.tag = 0
        self.flag_pulses: list[tuple[int, int]] = []
        self.state: dict[str, int] = {
            "i_rst": 0,
            "i_fatal_stop": 0,
            "i_head_tag": 0,
            "i_rob_empty": 1,
            "i_head_safe": 1,
            "i_csr_wb_pending": 0,
            "i_sq_committed_empty": 1,
            "i_int_take_armed": 0,
            "i_vl": self.m_rows,
            "i_vtype": make_vtype(32, 0),
            "i_altfmt": 0,
            "i_vstart": 0,
            "i_vxrm": 0,
            "i_frm": 0,
            "i_fp_read_data": 0,
            "i_rf_read_data": 0,
            "i_translate": 0,
            "i_eff_priv_u": 0,
            "i_sum": 0,
            "i_mxr": 0,
            "i_pm_mode": 0,
            "i_tlb_invalidate": 0,
            "i_walk_req_ready": 1,
            "i_walk_resp_valid": 0,
            "i_walk_resp": 0,
            "i_lc_req_ready": 1,
            "i_grant": 1,
        }
        self.pulses: dict[str, int] = {
            "i_lc_resp_valid": 0,
            "i_lc_resp_id": 0,
            "i_lc_resp_data": 0,
            "i_lc_resp_error": 0,
            "i_alloc": 0,
            "i_alloc_tag": 0,
            "i_alloc_is_varith": 0,
            "i_alloc_fault": 0,
            "i_alloc_is_vtox": 0,
            "i_alloc_is_vmem": 0,
            "i_alloc_is_vload": 0,
            "i_alloc_is_vcfg": 0,
            "i_alloc_vtype": 0,
            "i_alloc_vmt_idx": 0,
            "i_alloc_insn": 0,
            "i_alloc_is_vfscalar": 0,
            "i_alloc_2": 0,
            "i_alloc_tag_2": 0,
            "i_commit_valid": 0,
            "i_commit_tag": 0,
            "i_commit_exception": 0,
            "i_commit_value": 0,
            "i_vcfg_commit_valid": 0,
            "i_flush_all": 0,
            "i_flush_spec": 0,
            "i_flush_en": 0,
            "i_flush_tag": 0,
        }

    def next_tag(self) -> int:
        """Allocate the next sequential ROB tag."""
        t = self.tag
        self.tag = (self.tag + 1) % ROB_DEPTH
        return t

    async def tick(self, **overrides: int) -> dict[str, Any]:
        """Drive inputs for one cycle and sample key vec_unit outputs."""
        dut = self.dut
        await FallingEdge(dut.i_clk)
        vals = {**self.state, **self.pulses}
        for k, v in overrides.items():
            if k in self.state:
                self.state[k] = v
            vals[k] = v
        # When allocating into an empty ROB, a recycled tag
        # becomes a live head after its allocation edge, once the new
        # instruction has replaced any metadata left by a squash.
        if vals["i_alloc"] and vals["i_head_tag"] == vals["i_alloc_tag"]:
            vals["i_rob_empty"] = 1
        for name, value in vals.items():
            getattr(dut, name).value = value
        await Timer(1, unit="ns")
        comp = unpack_fu_complete(int(dut.o_vtox_complete.value))
        fp_fv = int(dut.o_fp_flags_valid.value)
        fp_fl = int(dut.o_fp_flags.value)
        csr_pend = int(dut.o_csr_pending.value)
        # Registers can start with any value, so the flags count only after reset.
        if fp_fv and not vals["i_rst"]:
            assert (csr_pend & 2) != 0, (
                "o_fp_flags_valid pulsed without o_csr_pending[1]"
            )
            self.flag_pulses.append((fp_fl, csr_pend))
        sample = {
            "comp": comp,
            "o_idle": int(dut.o_idle.value),
            "o_fp_flags_valid": fp_fv,
            "o_fp_flags": fp_fl,
            "o_csr_pending": csr_pend,
        }
        return sample

    async def reset(self) -> None:
        """Start the clock and hold synchronous reset for four cycles."""
        Clock(self.dut.i_clk, 10, unit="ns").start()
        self.state["i_rst"] = 1
        for _ in range(4):
            await self.tick()
        self.state["i_rst"] = 0
        await self.tick()

    async def wait_idle(self, limit: int = 400, *, expect_flags: int = 0) -> None:
        """Advance clock until vec_unit reports idle and check accumulated flag pulses."""
        for _ in range(limit):
            s = await self.tick()
            if s["o_idle"]:
                break
        else:
            raise AssertionError("vec_unit did not return idle")
        if expect_flags == 0:
            assert not self.flag_pulses, (
                f"unexpected FP flag pulses: {self.flag_pulses}"
            )
        else:
            assert len(self.flag_pulses) == 1, (
                f"expected 1 FP flag pulse ({expect_flags:#x}), got {self.flag_pulses}"
            )
            assert self.flag_pulses[0][0] == expect_flags, (
                f"FP flags {self.flag_pulses[0][0]:#x} != expected {expect_flags:#x}"
            )
        self.flag_pulses.clear()

    async def init_reg_via_vmv(self, vd: int, word: int) -> None:
        """Broadcast a 32-bit word into vector register vd via vmv.v.x."""
        t = self.next_tag()
        vt = make_vtype(32, 0)
        self.state["i_vl"] = self.m_rows
        self.state["i_vtype"] = vt
        self.state["i_vstart"] = 0
        self.state["i_head_tag"] = t
        self.state["i_rob_empty"] = 0
        await self.tick(
            i_alloc=1,
            i_alloc_tag=t,
            i_alloc_is_varith=1,
            i_alloc_vtype=vt,
            i_alloc_insn=enc_vmv_vx(vd),
        )
        # Allow alloc_q pipeline to populate rob_meta_q before commit.
        await self.tick()
        await self.tick(
            i_commit_valid=1,
            i_commit_tag=t,
            i_commit_value=word & 0xFFFFFFFF,
        )
        self.state["i_rob_empty"] = 1

    async def run_matrix_op(
        self,
        *,
        insn: int,
        lmul_code: int,
        vl: int,
        altfmt: int,
        frm: int = 0,
        vstart: int = 0,
        expect_trap: bool = False,
        expect_flags: int = 0,
        wait_for_idle: bool = True,
    ) -> dict[str, int]:
        """Allocate, head-service, and retire a matrix op through vec_unit."""
        self.flag_pulses.clear()
        t = self.next_tag()
        # Check register geometry even in the cases that inject an invalid
        # vstart or format directly at the head.
        assert not matrix_dispatch_illegal(
            self.vlen,
            0,
            2,
            lmul_code,
            (insn >> 7) & 31,
            (insn >> 15) & 31,
            (insn >> 20) & 31,
            0,
        )
        vt = make_vtype(32, lmul_code)
        self.state["i_vl"] = vl
        self.state["i_vtype"] = vt
        self.state["i_altfmt"] = altfmt
        self.state["i_frm"] = frm
        self.state["i_vstart"] = vstart
        self.state["i_head_tag"] = t
        self.state["i_rob_empty"] = 0

        await self.tick(
            i_alloc=1,
            i_alloc_tag=t,
            i_alloc_is_varith=1,
            i_alloc_vtype=vt,
            i_alloc_insn=insn,
        )

        # Wait for head-service completion on CDB slot 6 (o_vtox_complete).
        comp: dict[str, int] | None = None
        for _ in range(100):
            s = await self.tick()
            if s["comp"]["valid"] and s["comp"]["tag"] == t:
                comp = s["comp"]
                break
        assert comp is not None, "matrix head service did not complete"

        if expect_trap:
            assert comp["exception"] == 1, f"expected trap, got {comp}"
            assert comp["exc_cause"] == 2, f"expected cause 2, got {comp}"
            await self.tick(
                i_commit_valid=1,
                i_commit_tag=t,
                i_commit_exception=1,
                i_commit_value=comp["value"],
            )
            self.state["i_rob_empty"] = 1
            if wait_for_idle:
                await self.wait_idle(expect_flags=0)
            return comp

        assert comp["exception"] == 0, f"unexpected trap: {comp}"
        assert comp["value"] == altfmt, (
            f"head service captured altfmt {comp['value']:#x}, want {altfmt:#x}"
        )
        await self.tick(
            i_commit_valid=1,
            i_commit_tag=t,
            i_commit_exception=0,
            i_commit_value=comp["value"],
        )
        self.state["i_rob_empty"] = 1
        if wait_for_idle:
            await self.wait_idle(expect_flags=expect_flags)
        return comp

    async def read_elem0_via_vmv_xs(self, vs2: int) -> int:
        """Read element 0 of vector register vs2 via off-head vmv.x.s."""
        t = self.next_tag()
        vt = make_vtype(32, 0)
        self.state["i_vtype"] = vt
        self.state["i_vl"] = self.m_rows
        self.state["i_vstart"] = 0
        self.state["i_head_tag"] = t
        self.state["i_rob_empty"] = 0
        await self.tick(
            i_alloc=1,
            i_alloc_tag=t,
            i_alloc_is_vtox=1,
            i_alloc_vtype=vt,
            i_alloc_insn=enc_vmv_xs(vs2),
        )
        comp: dict[str, int] | None = None
        for _ in range(300):
            s = await self.tick()
            if s["comp"]["valid"] and s["comp"]["tag"] == t:
                comp = s["comp"]
                break
        assert comp is not None, f"vmv.x.s v{vs2} did not complete"
        assert comp["exception"] == 0
        await self.tick(
            i_commit_valid=1,
            i_commit_tag=t,
            i_commit_value=comp["value"],
        )
        self.state["i_rob_empty"] = 1
        return comp["value"] & 0xFFFFFFFF


async def check_delayed_commit(bench: MatrixUnitBench) -> None:
    """Hold the v31 read until commit and allow the v15 read to pass."""
    dut = bench.dut
    vt = make_vtype(32, 0)
    for r in range(16, 32):
        await bench.init_reg_via_vmv(r, 11)
    for r, value in ((0, 0x11111111), (1, 0x22222222), (15, 19)):
        await bench.init_reg_via_vmv(r, value)
    await bench.wait_idle()
    for src in (15, 31):
        mx, read = bench.next_tag(), bench.next_tag()
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=mx,
            i_alloc_is_varith=1,
            i_alloc_vtype=vt,
            i_alloc_insn=matrix_word("v8wmmacc.vv", 16, 0, 1),
            i_rob_empty=1,
            i_head_tag=mx,
            i_vl=16,
            i_altfmt=0,
            i_vtype=vt,
        )
        for _ in range(30):
            done = (await bench.tick(i_rob_empty=0))["comp"]
            if done["valid"]:
                break
        assert done["valid"] and done["tag"] == mx and not done["exception"]
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=read,
            i_alloc_is_vtox=1,
            i_alloc_vtype=vt,
            i_alloc_insn=enc_vmv_xs(src),
        )
        assert not (int(dut.head_mx_q.value) & (1 << mx))
        blocked = False
        early: list[int] = []
        for _ in range(16):
            packet = (await bench.tick())["comp"]
            if int(dut.ov_tag_q.value) == read and int(dut.ov_vs2.value) == src:
                blocked |= bool(int(dut.ov_rob_blk.value) & (1 << mx))
            if packet["valid"]:
                assert packet["tag"] == read and not packet["exception"]
                early.append(packet["value"])
        assert early == ([19] if src == 15 else [])
        assert blocked == (src == 31)
        await bench.tick(i_commit_valid=1, i_commit_tag=mx, i_commit_value=0)
        bench.state["i_head_tag"] = read
        if src == 31:
            for _ in range(100):
                packet = (await bench.tick())["comp"]
                if packet["valid"]:
                    break
            assert packet["valid"] and packet["tag"] == read and not packet["exception"]
            # Two updates, each with eight 1 x 2 products.
            assert packet["value"] == 11 + 2 * 8 * 2
        await bench.tick(i_commit_valid=1, i_commit_tag=read)
        bench.state["i_rob_empty"] = 1
        await bench.wait_idle()


async def check_fast_head(bench: MatrixUnitBench, op: str) -> None:
    """Preallocate a matrix behind a retiring move and observe X_OUT at +1."""
    m = bench.m_rows
    for reg in range(4):
        await bench.init_reg_via_vmv(reg, 0)
    for col in range(m):
        await bench.init_reg_via_vmv(m + col, 0x3F800000)
    await bench.wait_idle()
    bf16 = op == "vfwmmacc.vv"
    vt = make_vtype(32, 1)
    insn = matrix_word(op, m, 0, 2)
    # The older move clears vstart on the same edge that checks the new
    # bounds. A stale value of one must not poison the legal operation.
    for vl, altfmt, trap in [(2, 3 if bf16 else 2, 0), (1, 3, 1)] + (
        [(2, 0, 1)] if bf16 else []
    ):
        old, tag = bench.next_tag(), bench.next_tag()
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=old,
            i_alloc_is_varith=1,
            i_alloc_vtype=vt,
            i_alloc_insn=enc_vmv_vx(8 if m == 16 else 24),
            i_head_tag=old,
            i_rob_empty=1,
            i_vtype=vt,
            i_vl=vl,
            i_vstart=int(not trap),
            i_altfmt=altfmt,
            i_frm=0,
        )
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=tag,
            i_alloc_is_varith=1,
            i_alloc_vtype=vt,
            i_alloc_insn=insn,
            i_rob_empty=0,
        )
        await bench.tick()
        s = await bench.tick(
            i_commit_valid=1,
            i_commit_tag=old,
            i_commit_value=0,
            i_head_tag=tag,
        )
        assert not s["comp"]["valid"]
        assert int(bench.dut.group_fast.value) and int(bench.dut.xs_start.value)
        comp = (await bench.tick(i_vstart=0))["comp"]
        assert comp["valid"] and comp["tag"] == tag
        assert comp["value"] == altfmt and comp["exception"] == trap, comp
        if trap:
            assert comp["exc_cause"] == 2
        await bench.tick(
            i_commit_valid=1,
            i_commit_tag=tag,
            i_commit_value=comp["value"],
            i_commit_exception=trap,
        )
        bench.state["i_rob_empty"] = 1
        await bench.wait_idle()
        for col in range(m):
            assert await bench.read_elem0_via_vmv_xs(m + col) == 0x3F800000
    bench.dut._log.info("Fast matrix head checked for %s", op)


async def check_redirects(
    bench: MatrixUnitBench,
    *,
    insn: int,
    altfmt: int,
    c: int,
    want: list[int],
    flags: int = 0,
) -> None:
    """Redirect on every pre-commit and post-commit cycle, including CDB stalls.

    A trap or debug entry discards speculative head service. The VIQ holds
    retired work and must drain it with the original operands even if the
    handler immediately changes configuration and saves the C registers.
    """
    m = bench.m_rows
    vt = make_vtype(32, 0)
    for col in range(m):
        await bench.init_reg_via_vmv(m + col, c)
    await bench.wait_idle()

    for col in range(m):
        init = await bench.read_elem0_via_vmv_xs(m + col)
        assert init == c, (m, col, init, c)

    # Block the completion port for two extra clocks. Repeat through the
    # first grant, including an accepted result that never retires.
    for cut in range(100):
        t = bench.next_tag()
        await bench.tick(
            i_alloc=1,
            i_alloc_tag=t,
            i_alloc_is_varith=1,
            i_alloc_insn=insn,
            i_alloc_vtype=vt,
            i_vtype=vt,
            i_vl=m,
            i_vstart=0,
            i_altfmt=altfmt,
            i_frm=0,
            i_head_tag=t,
            i_rob_empty=0,
            i_grant=0,
        )
        held = 0
        for _ in range(cut):
            comp = (await bench.tick(i_grant=int(held == 2)))["comp"]
            if comp["valid"]:
                assert (
                    comp["tag"] == t
                    and comp["value"] == altfmt
                    and not comp["exception"]
                )
                held += 1
        # Flush discards the current ROB on this edge. It is empty on the next.
        await bench.tick(i_flush_all=1, i_flush_spec=1, i_grant=0)
        assert not (await bench.tick(i_rob_empty=1, i_grant=1))["comp"]["valid"]
        await bench.wait_idle()
        for col in range(m):
            got = await bench.read_elem0_via_vmv_xs(m + col)
            assert got == c, (cut, held, col, got, c)
        if held == 3:
            break
    else:
        raise AssertionError("no stalled matrix completion")

    # Measure the whole interval, including cpush and the last write.
    cycles = 0
    for offset in range(-1, 400):
        if offset >= cycles:
            break
        for col in range(m):
            await bench.init_reg_via_vmv(m + col, c)
        await bench.wait_idle()
        await bench.run_matrix_op(
            insn=insn, lmul_code=0, vl=m, altfmt=altfmt, wait_for_idle=False
        )
        if offset == -1:
            while not (await bench.tick())["o_idle"]:
                cycles += 1
                assert cycles < 400
            assert cycles > 4
        else:
            for _ in range(offset):
                assert not (await bench.tick())["o_idle"]
            await bench.tick(
                i_flush_all=1,
                i_flush_spec=1,
                i_altfmt=altfmt ^ 3,
                i_frm=3,
                i_vl=0,
                i_vtype=make_vtype(8, 0),
            )
        for col in reversed(range(m)):
            got = await bench.read_elem0_via_vmv_xs(m + col)
            assert got == want[col], (offset, col, got, want[col])
        await bench.wait_idle(expect_flags=flags)
    bench.dut._log.info(
        "Matrix flush offsets before commit %d, after commit %d", cut + 1, cycles
    )


@cocotb.test()
async def vec_unit_matrix_flow_and_hazards(dut: Any) -> None:
    """Test head service, altfmt/frm capture, traps, VL=0, flags, and C-tile hazards."""
    bench = MatrixUnitBench(dut)
    await bench.reset()
    vlen = bench.vlen
    m_rows = bench.m_rows
    prof = ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    )
    zvvm_int = prof.integer
    zvvm_bf16 = prof.bf16
    assert zvvm_int or zvvm_bf16

    if zvvm_int:
        await check_fast_head(bench, "vqmmacc.vv")
        if vlen == 512:
            await check_delayed_commit(bench)
    if zvvm_bf16:
        await check_fast_head(bench, "vfwmmacc.vv")
    rng = random.Random(9041 + vlen)
    ref = [0] * 32
    for r in range(32):
        w = rng.getrandbits(32)
        await bench.init_reg_via_vmv(r, w)
        ref[r] = make_word_pattern(vlen, w)
    await bench.wait_idle()

    vd = m_rows  # Select the second aligned accumulator group.
    high_c = vd + m_rows - 1

    if zvvm_int:
        # 1. C-tile reservation hazard at LMUL=1 for integer matrix multiply.
        vs1 = 2
        vs2 = 3
        insn_q = matrix_word("vqmmacc.vv", vd, vs1, vs2)
        int_gemm(
            ref,
            vlen,
            lmul=1,
            w=4,
            vl=m_rows,
            signed_a=True,
            signed_b=False,
            vs1=vs1,
            vs2=vs2,
            vd=vd,
            lam=1,
        )
        await bench.run_matrix_op(
            insn=insn_q,
            lmul_code=0,
            vl=m_rows,
            altfmt=2,
            wait_for_idle=False,
        )
        got_high = await bench.read_elem0_via_vmv_xs(high_c)
        assert got_high == (ref[high_c] & 0xFFFFFFFF)
        await bench.wait_idle()

        # 2. Sample all three integer opcodes and all four signedness modes.
        for op, w, altfmt, lmul_code, lmul, n_cols in (
            ("vwmmacc.vv", 2, 0, 1, 2, m_rows),
            ("vqmmacc.vv", 4, 1, 0, 1, m_rows - 1),
            ("v8wmmacc.vv", 8, 3, 1, 2, m_rows),
            ("v8wmmacc.vv", 8, 2, 0, 1, 1),
        ):
            insn = matrix_word(op, vd, 0, 2)
            int_gemm(
                ref,
                vlen,
                lmul=lmul,
                w=w,
                vl=n_cols * lmul,
                signed_a=(altfmt & 1) == 0,
                signed_b=(altfmt & 2) == 0,
                vs1=0,
                vs2=2,
                vd=vd,
                lam=1,
            )
            await bench.run_matrix_op(
                insn=insn,
                lmul_code=lmul_code,
                vl=n_cols * lmul,
                altfmt=altfmt,
                wait_for_idle=True,
            )
            for col in range(m_rows):
                assert await bench.read_elem0_via_vmv_xs(vd + col) == (
                    ref[vd + col] & 0xFFFFFFFF
                )

        # 3. Integer VL=0, VL%LMUL!=0, and vstart!=0 head checks.
        await bench.run_matrix_op(
            insn=matrix_word("vqmmacc.vv", vd, 0, 4 if m_rows == 8 else 8),
            lmul_code=2,
            vl=0,
            altfmt=3,
            expect_trap=False,
            wait_for_idle=True,
        )
        await bench.run_matrix_op(
            insn=matrix_word("vqmmacc.vv", vd, 0, 4 if m_rows == 8 else 8),
            lmul_code=2,
            vl=2,
            altfmt=0,
            expect_trap=True,
            wait_for_idle=True,
        )
        await bench.run_matrix_op(
            insn=matrix_word("vwmmacc.vv", vd, 0, 2),
            lmul_code=0,
            vl=m_rows,
            altfmt=0,
            vstart=1,
            expect_trap=True,
            wait_for_idle=True,
        )

    if zvvm_bf16:
        # 4. BF16 i_altfmt != 2'b11 traps at ROB head for all three invalid values (00, 01, 10),
        #    leaving VRF undisturbed and emitting zero flags.
        for bad_altfmt in (0, 1, 2):
            await bench.run_matrix_op(
                insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
                lmul_code=0,
                vl=m_rows,
                altfmt=bad_altfmt,
                frm=RNE,
                expect_trap=True,
                wait_for_idle=True,
            )
            for col in range(m_rows):
                assert await bench.read_elem0_via_vmv_xs(vd + col) == (
                    ref[vd + col] & 0xFFFFFFFF
                )

        # 5. BF16 VL%LMUL!=0 and vstart!=0 head traps (even with valid altfmt == 2'b11).
        await bench.run_matrix_op(
            insn=matrix_word("vfwmmacc.vv", vd, 0, 4 if m_rows == 8 else 8),
            lmul_code=2,
            vl=2,
            altfmt=3,
            frm=RNE,
            expect_trap=True,
            wait_for_idle=True,
        )
        await bench.run_matrix_op(
            insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
            lmul_code=0,
            vl=m_rows,
            altfmt=3,
            frm=RNE,
            vstart=1,
            expect_trap=True,
            wait_for_idle=True,
        )

        # 6. BF16 VL = 0 is legal with altfmt == 2'b11: no trap, 0 flags, VRF untouched.
        await bench.run_matrix_op(
            insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
            lmul_code=1,
            vl=0,
            altfmt=3,
            frm=RNE,
            expect_trap=False,
            expect_flags=0,
            wait_for_idle=True,
        )

        # 7. Exact flag-free BF16 op -> o_fp_flags_valid MUST remain 0.
        exact_ab = (0x4000 << 16) | 0x3F80
        await bench.init_reg_via_vmv(0, exact_ab)
        await bench.init_reg_via_vmv(2, exact_ab)
        ref[0] = make_word_pattern(vlen, exact_ab)
        ref[2] = make_word_pattern(vlen, exact_ab)
        for col in range(m_rows):
            await bench.init_reg_via_vmv(vd + col, 0x3F800000)
            ref[vd + col] = make_word_pattern(vlen, 0x3F800000)
        await bench.wait_idle()

        want_fl = bf16_gemm(ref, vlen, 1, m_rows, RNE, 0, 2, vd)
        assert want_fl == 0
        await bench.run_matrix_op(
            insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
            lmul_code=0,
            vl=m_rows,
            altfmt=3,
            frm=RNE,
            expect_flags=0,
            wait_for_idle=True,
        )
        for col in range(m_rows):
            assert await bench.read_elem0_via_vmv_xs(vd + col) == (
                ref[vd + col] & 0xFFFFFFFF
            )

        # 8. BF16 C-tile reservation hazard at LMUL=1 + inexact fflags + frm propagation:
        #    load the 0x4285a039 RTO-vs-FMA vector into A/B/C, issue vfwmmacc.vv, and
        #    immediately issue off-head vmv.x.s on highest column v[vd + M - 1].
        a_rto = (0x3E3D << 16) | 0x41C3
        b_rto = (0x3B01 << 16) | 0x4030
        c_rto = 0xBE5FEB97
        await bench.init_reg_via_vmv(0, a_rto)
        await bench.init_reg_via_vmv(2, b_rto)
        ref[0] = make_word_pattern(vlen, a_rto)
        ref[2] = make_word_pattern(vlen, b_rto)
        for col in range(m_rows):
            await bench.init_reg_via_vmv(vd + col, c_rto)
            ref[vd + col] = make_word_pattern(vlen, c_rto)
        await bench.wait_idle()

        want_fl = bf16_gemm(ref, vlen, 1, m_rows, RNE, 0, 2, vd)
        want_fl_rne = want_fl
        assert want_fl != 0
        assert (ref[high_c] & 0xFFFFFFFF) == 0x4285A039
        await bench.run_matrix_op(
            insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
            lmul_code=0,
            vl=m_rows,
            altfmt=3,
            frm=RNE,
            wait_for_idle=False,
        )
        got_high = await bench.read_elem0_via_vmv_xs(high_c)
        assert got_high == 0x4285A039, (
            f"BF16 C-tile hazard on v{high_c}: got {got_high:#010x}"
        )
        await bench.wait_idle(expect_flags=want_fl)

        # 9. Verify all 5 rounding modes propagate cleanly through VIQ i_frm.
        for frm in (RNE, RTZ, RDN, RUP, RMM):
            for col in range(m_rows):
                await bench.init_reg_via_vmv(vd + col, c_rto)
                ref[vd + col] = make_word_pattern(vlen, c_rto)
            await bench.wait_idle()
            want_fl = bf16_gemm(ref, vlen, 1, m_rows - 1, frm, 0, 2, vd)
            await bench.run_matrix_op(
                insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
                lmul_code=0,
                vl=m_rows - 1,
                altfmt=3,
                frm=frm,
                expect_flags=want_fl,
                wait_for_idle=True,
            )
            for col in range(m_rows):
                assert await bench.read_elem0_via_vmv_xs(vd + col) == (
                    ref[vd + col] & 0xFFFFFFFF
                )

    if zvvm_bf16:
        await check_redirects(
            bench,
            insn=matrix_word("vfwmmacc.vv", vd, 0, 2),
            altfmt=3,
            c=0xBE5FEB97,
            want=[0x4285A039] * m_rows,
            flags=want_fl_rne,
        )
    if zvvm_int:
        # Distinct C and product words make a lost or repeated write observable.
        ref = [0] * 32
        for r, value in ((0, 0x03020104), (2, 0x02030401)):
            await bench.init_reg_via_vmv(r, value)
            ref[r] = make_word_pattern(vlen, value)
        for col in range(m_rows):
            ref[vd + col] = make_word_pattern(vlen, 7)
        int_gemm(ref, vlen, 1, 4, m_rows, True, False, 0, 2, vd)
        await check_redirects(
            bench,
            insn=matrix_word("vqmmacc.vv", vd, 0, 2),
            altfmt=2,
            c=7,
            want=[ref[vd + j] & 0xFFFFFFFF for j in range(m_rows)],
        )

    dut._log.info(
        f"Passed vec_unit matrix integration at VLEN={vlen} int={int(zvvm_int)} bf16={int(zvvm_bf16)}"
    )


@cocotb.test()
async def vec_unit_matrix_memory_order(dut: Any) -> None:
    """Keep all of A, B and C reserved through asynchronous memory traffic."""
    from .test_vec_unit_memorder import BASE, Harness, Op, initial_memory

    rows = len(dut.u_engine.o_xr_data) // 32
    vd = max(8, rows)
    other = 12 if rows == 16 else 20

    class MatrixTraffic(Harness):
        def observe(self) -> None:
            busy = bool(dut.u_engine.mx_busy_q.value)
            self.note("matrix", bool(dut.pop_mx_exec.value))
            self.note("concurrent", busy and bool(dut.vmu_xw_en.value))
            self.note(
                "early", bool(dut.desc_early.value) and bool(dut.vmu_accept.value)
            )
            if busy:
                assert not dut.pop.value
                if dut.vmu_xw_en.value:
                    assert (
                        8 <= int(dut.vmu_xw_addr.value) < vd
                        or int(dut.vmu_xw_addr.value) >= vd + rows
                    )
                if dut.vmu_accept.value and dut.vmem_desc_is_store_q.value:
                    # Stores may read A or B. Only C is being written.
                    src = int(dut.vmem_desc_vd_vs3_q.value)
                    assert src < vd or src >= vd + rows

    Clock(dut.i_clk, 10, unit="ns").start()
    forms: list[tuple[str, int]] = []
    profile = ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=len(dut.u_engine.o_xr_data),
    )
    if profile.integer:
        forms.append(("vqmmacc.vv", 0))
    if profile.bf16:
        forms.append(("vfwmmacc.vv", 3))
    assert forms
    for kind, fmt in forms:
        rng = random.Random(0xACCE55 + fmt)
        h = MatrixTraffic(dut, rng, initial_memory(rng))
        h.bench.state["i_altfmt"] = fmt
        await h.bench.reset()
        # LMUL 4. A occupies v0..3, B v4..7. Touch both ends of C.
        # Independent loads outside all three groups may pass.
        high = vd + rows - 4
        mx = Op(kind, vd, 0, 4, scalar=fmt)
        groups = [0, 4, *range(vd, vd + rows, 4)]
        ops = [Op("vmv", r, scalar=0x3F803F80) for r in groups]
        for i, reg in enumerate((0, 4, vd, high)):
            ops.extend(
                (
                    Op("vle", reg, addr=BASE + 256 * i),
                    mx,
                    Op("vse", high, addr=BASE + 0x1000 + 256 * i),
                    mx,
                    Op("vle", reg, addr=BASE + 0x400 + 256 * i),
                    Op("vse", reg, addr=BASE + 0x1400 + 256 * i),
                    mx,
                    Op("vle", other, addr=BASE + 0x800 + 256 * i),
                    Op("vse", other, addr=BASE + 0x1800 + 256 * i),
                )
            )
        ops.extend(Op("vse", r, addr=BASE + 0x2000 + 64 * r) for r in groups)
        await h.run(ops, lmul=4)
        dut._log.info("Matrix memory order %s VLEN %d %s", kind, h.vlen, h.events)
        assert h.events.get("matrix") == 12
        if h.early_load:
            assert h.events.get("early") and h.events.get("concurrent")
    if profile.tile:
        await _check_tile_matrix_memorder(dut, profile)


async def _check_tile_matrix_memorder(dut: Any, profile: ZvvmProfile) -> None:
    """Check tile-matrix overlap, matrix-supplied masks, and e8,m1/e8,m8 tiles.

    With early loads enabled, a transposed tile load overlaps BF16 execution
    and replaces source B at all three widths, a transposed store reads the
    final two accumulator registers after BF16 execution, and a transposed
    tile load overlaps integer execution and replaces those final two
    accumulator registers at all three widths. A matrix product supplies the
    mask for the following stores. The test also checks linear e8,m1 transfers
    and eight active positions in both masked e8,m8 layouts, including element
    VLEN-1.
    """
    from .test_vec_unit_memorder import BASE, Harness

    vlen = len(dut.u_engine.o_xr_data)
    m_rows = vlen // 32
    vbytes = vlen // 8
    c_hi = max(8, m_rows)
    c_upper = c_hi + m_rows - 2

    rng = random.Random(0x711E_0000 + vlen)
    mem_size = 0x2000
    bf16_pool = [
        0x3F80,
        0x4000,
        0xBF80,
        0x3FC0,
        0x3EAB,
        0xC023,
        0x4047,
        0x3D85,
        0x3F81,
        0x4001,
    ]
    f32_pool = [0x3F800000, 0x40000000, 0xBF800000, 0x3F000000, 0x40400000, 0xC0200000]
    init_mem: dict[int, int] = {}
    for w in range(mem_size // 4):
        if w < 0x200:
            word = bf16_pool[rng.randrange(len(bf16_pool))] | (
                bf16_pool[rng.randrange(len(bf16_pool))] << 16
            )
        else:
            word = f32_pool[rng.randrange(len(f32_pool))]
        for k in range(4):
            init_mem[BASE + 4 * w + k] = (word >> (8 * k)) & 0xFF

    # Seed sparse e8,m8 boundary mask (bits 0, 1, 31, 32, mid-1, mid, last-1, last) at +0x1F00.
    vl_e8m8 = vlen
    mask_bits = {
        0,
        1,
        31,
        32,
        vl_e8m8 // 2 - 1,
        vl_e8m8 // 2,
        vl_e8m8 - 2,
        vl_e8m8 - 1,
    }
    mask_val = sum(1 << bit for bit in mask_bits)
    for k in range(vbytes):
        init_mem[BASE + 0x1F00 + k] = (mask_val >> (8 * k)) & 0xFF

    h = Harness(dut, rng, init_mem)
    h.checking = False
    b = h.bench
    b.scalar_regs[11] = 5  # non-linear LD = 5
    b.scalar_regs[12] = 0  # natural LD = 0 (linear span)
    b.state["i_unc_port_ready"] = 1
    b.pulse_defaults.update(i_unc_resp_valid=0, i_unc_resp_data=0, i_unc_resp_error=0)

    await b.tick(i_rst=1)
    await b.tick(i_rst=1)
    await b.tick(i_rst=0)

    regs = [0] * 32
    mem = dict(init_mem)

    def ref_tile(
        store: bool,
        trans: bool,
        sew: int,
        lmul: int,
        vl: int,
        vd: int,
        base: int,
        rs2_val: int,
        vm: int = 1,
    ) -> None:
        nbytes = sew // 8
        epr = vlen // sew
        elem_mask = (1 << sew) - 1
        walk = TileWalk(vlen, sew, lmul, not trans, base, rs2_val)
        for i in range(vl):
            if vm or ((regs[0] >> i) & 1):
                pa = walk.addr
                re = walk.reg_elem()
                r = vd + (re // epr)
                off_bits = (re % epr) * sew
                if store:
                    val = (regs[r] >> off_bits) & elem_mask
                    for k in range(nbytes):
                        mem[pa + k] = (val >> (8 * k)) & 0xFF
                else:
                    val = sum((mem.get(pa + k, 0) << (8 * k)) for k in range(nbytes))
                    regs[r] = (regs[r] & ~(elem_mask << off_bits)) | (val << off_bits)
            walk.advance()

    async def run_stream(
        ops: list[dict[str, Any]],
        *,
        sew: int,
        lmul: int,
        vl: int,
        altfmt: int,
        watch_mask: int = 0,
        mx_res_mask: int = 0,
    ) -> dict[str, int]:
        lmul_code = {1: 0, 2: 1, 4: 2, 8: 3}[lmul]
        vtype = make_vtype(sew, lmul_code=lmul_code)
        b.state["i_altfmt"] = altfmt
        b.set_state(i_vl=vl, i_vtype=vtype, i_frm=0, i_grant=1, i_vstart=0)
        rob: list[dict[str, Any]] = []
        next_op = 0
        next_tag = 0
        commit: dict[str, int] = {}
        cdb_at: dict[int, int] = {}
        cdb_val: dict[int, int] = {}
        stats = {
            "mx_with_vmu": 0,
            "op_overlap": 0,
            "op_conflict_hold": 0,
            "flags_or": 0,
            "flag_pulses": 0,
        }

        for _ in range(40000):
            pulses: dict[str, int] = dict(commit)
            commit = {}
            if next_op < len(ops) and len(rob) < 8:
                op = ops[next_op]
                is_vmem = op["kind"] == "vmem"
                if not is_vmem or h.free_vmt:
                    vmt = h.free_vmt.pop(0) if is_vmem else 0
                    pulses.update(
                        i_alloc=1,
                        i_alloc_tag=next_tag,
                        i_alloc_is_varith=int(not is_vmem),
                        i_alloc_is_vtox=0,
                        i_alloc_is_vmem=int(is_vmem),
                        i_alloc_is_vload=int(is_vmem and not op["store"]),
                        i_alloc_vtype=vtype,
                        i_alloc_vmt_idx=vmt,
                        i_alloc_insn=op["insn"],
                    )
                    rob.append({"tag": next_tag, "op": op, "alloc": h.cycle})
                    next_tag = (next_tag + 1) % ROB_DEPTH
                    next_op += 1
            if rob:
                head_op = rob[0]["op"]
                first_mx = rob[0]["alloc"] == h.cycle and head_op["kind"] == "matrix"
                b.set_state(
                    i_rob_empty=int(first_mx),
                    i_head_tag=rob[0]["tag"],
                    i_rf_read_data=head_op.get("addr", BASE),
                )
            else:
                b.set_state(i_rob_empty=1, i_head_tag=next_tag)

            pulses.update(h.respond())
            pulses["i_lc_req_ready"] = int(rng.random() < 0.70)
            s = await h.step(pulses)
            h.accept(s["req"])

            mx_busy = int(dut.u_engine.mx_busy_q.value)
            if mx_busy and not int(dut.vmu_idle.value):
                stats["mx_with_vmu"] += 1
            if mx_busy and watch_mask:
                ctx_masks = int(dut.vmu_ctx_mask.value)
                ctx_live = int(dut.vmu_ctx_load_kept.value) | int(
                    dut.vmu_ctx_store_kept.value
                )
                wb_holds = int(dut.vmu_wb_hold.value)
                arith_res = int(dut.arith_res_rd_q.value) | int(
                    dut.arith_res_wr_q.value
                )
                for ctx_idx in (0, 1):
                    cmask = (ctx_masks >> (32 * ctx_idx)) & 0xFFFF_FFFF
                    if ((ctx_live >> ctx_idx) & 1) and (cmask & watch_mask):
                        stats["op_overlap"] += 1
                        if ((wb_holds >> ctx_idx) & 1) and (
                            cmask & watch_mask & arith_res
                        ):
                            stats["op_conflict_hold"] += 1
            if mx_busy and mx_res_mask and int(dut.vmu_xw_en.value):
                wreg = int(dut.vmu_xw_addr.value)
                assert not ((1 << wreg) & mx_res_mask), (
                    f"VMU wrote reserved matrix reg v{wreg} while mx_busy_q=1"
                )
            if int(dut.o_fp_flags_valid.value):
                assert (int(dut.o_csr_pending.value) >> 1) & 1, (
                    "FP flags pulsed without o_csr_pending[1]"
                )
                stats["flags_or"] |= int(dut.o_fp_flags.value)
                stats["flag_pulses"] += 1

            if s["comp"]["valid"]:
                assert not s["comp"]["exception"], s["comp"]
                tag = s["comp"]["tag"]
                cdb_at[tag] = h.cycle
                cdb_val[tag] = s["comp"]["value"]

            h.release_vmt(s["done_mask"])
            if rob:
                head = rob[0]
                if head["op"]["kind"] in ("vmem", "matrix"):
                    ok = (
                        head["tag"] in cdb_at
                        and h.cycle - cdb_at[head["tag"]] >= 1
                        and not s["commit_hold"]
                    )
                else:
                    ok = h.cycle - head["alloc"] >= 2 and not s["commit_hold"]
                if ok:
                    rob.pop(0)
                    cval = cdb_val.pop(head["tag"], head["op"].get("scalar", 0))
                    cdb_at.pop(head["tag"], None)
                    commit = {
                        "i_commit_valid": 1,
                        "i_commit_tag": head["tag"],
                        "i_commit_value": cval & MASK64,
                        "i_head_tag": (head["tag"] + 1) % ROB_DEPTH,
                    }
            if (
                next_op == len(ops)
                and not rob
                and not commit
                and not pulses.get("i_commit_valid")
                and not h.pending
                and s["idle"]
                and len(h.free_vmt) == 4
            ):
                break
        else:
            raise AssertionError("tile-matrix memorder stream timed out")
        return stats

    # Phase A1: Transposed tile load overlaps BF16 (or integer) execution and
    # replaces source B (v4..5) at all three widths, followed by a transposed
    # store reading the final two accumulator registers (c_upper..c_upper+1).
    lmul = 2
    vl = 2 * m_rows
    b_mask = 0x3 << 4
    c_upper_mask = 0x3 << c_upper
    mx_res_mask = (0x3 << 0) | b_mask | (((1 << m_rows) - 1) << c_hi)

    p1a_ops: list[dict[str, Any]] = []
    for g in range(0, m_rows, 2):
        addr = BASE + 0x800 + g * vbytes
        p1a_ops.append(
            {
                "kind": "vmem",
                "store": False,
                "insn": tile_word(False, False, 0, 1, 12, 10, c_hi + g),
                "addr": addr,
            }
        )
        ref_tile(False, False, 32, lmul, vl, c_hi + g, addr, 0)

    # Live tile loads for A (v0..1) and B (v4..5), plus tile stores reading B
    # and the final two accumulator registers before the first matrix op.
    for reg, off, st in (
        (0, 0x000, False),
        (4, 0x100, False),
        (4, 0xC00, True),
        (c_upper, 0xC80, True),
    ):
        p1a_ops.append(
            {
                "kind": "vmem",
                "store": st,
                "insn": tile_word(st, False, 0, 1, 12, 10, reg),
                "addr": BASE + off,
            }
        )
        ref_tile(st, False, 32, lmul, vl, reg, BASE + off, 0)

    op1 = "vfwmmacc.vv" if profile.bf16 else "vqmmacc.vv"
    p1a_ops.append({"kind": "matrix", "insn": matrix_word(op1, c_hi, 0, 4)})
    if profile.bf16:
        exp_flags1 = bf16_gemm(regs, vlen, lmul, vl, 0, 0, 4, c_hi)
    else:
        int_gemm(regs, vlen, lmul, 4, vl, False, False, 0, 4, c_hi)
        exp_flags1 = 0

    # Transposed load replaces source B (WAR) while op1 runs; transposed store
    # reads the updated final two accumulator registers (RAW) afterwards.
    p1a_ops.append(
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, True, 0, 1, 12, 10, 4),
            "addr": BASE + 0x200,
        }
    )
    ref_tile(False, True, 32, lmul, vl, 4, BASE + 0x200, 0)
    p1a_ops.append(
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, True, 0, 1, 12, 10, c_upper),
            "addr": BASE + 0xD00,
        }
    )
    ref_tile(True, True, 32, lmul, vl, c_upper, BASE + 0xD00, 0)

    s1a = await run_stream(
        p1a_ops,
        sew=32,
        lmul=lmul,
        vl=vl,
        altfmt=0b11,
        watch_mask=b_mask,
        mx_res_mask=mx_res_mask,
    )
    dut._log.info(
        "Tile-matrix Phase A1 VLEN %d stats=%s exp_flags=%#x", vlen, s1a, exp_flags1
    )
    assert s1a["flags_or"] == exp_flags1, (s1a["flags_or"], exp_flags1)
    assert s1a["flag_pulses"] == (1 if exp_flags1 else 0), s1a
    if h.early_load:
        assert s1a["op_overlap"] > 0 and s1a["op_conflict_hold"] > 0, s1a
    assert any(
        h.mem[BASE + 0xD00 + k] != init_mem[BASE + 0xD00 + k] for k in range(2 * vbytes)
    ), f"Phase A1 VLEN={vlen}: RAW store at +0xd00 did not observe updated c_upper"
    for off in range(mem_size):
        assert h.mem[BASE + off] == mem[BASE + off], (
            f"Phase A1 VLEN={vlen} +{off:#x}: {h.mem[BASE + off]:#x} != {mem[BASE + off]:#x}"
        )

    # Phase A2: Second matrix op immediately followed by a transposed tile load
    # overwriting the final two accumulator registers (WAW) at all three widths.
    p1b_ops: list[dict[str, Any]] = []
    op2 = "vqmmacc.vv" if profile.integer else "vfwmmacc.vv"
    exp_flags2 = 0
    # The integer product at VLEN 128 is as short as the load's way to the memory
    # unit. Issue two: the second waits for the first, and the load overlaps it.
    for _ in range(2 if profile.integer else 1):
        p1b_ops.append({"kind": "matrix", "insn": matrix_word(op2, c_hi, 0, 4)})
        if profile.integer:
            int_gemm(regs, vlen, lmul, 4, vl, False, False, 0, 4, c_hi)
        else:
            exp_flags2 = bf16_gemm(regs, vlen, lmul, vl, 0, 0, 4, c_hi)

    p1b_ops.append(
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, True, 0, 1, 12, 10, c_upper),
            "addr": BASE + 0x300,
        }
    )
    ref_tile(False, True, 32, lmul, vl, c_upper, BASE + 0x300, 0)

    for g in range(0, m_rows, 2):
        addr = BASE + 0x400 + g * vbytes
        p1b_ops.append(
            {
                "kind": "vmem",
                "store": True,
                "insn": tile_word(True, True, 0, 1, 12, 10, c_hi + g),
                "addr": addr,
            }
        )
        ref_tile(True, True, 32, lmul, vl, c_hi + g, addr, 0)
    p1b_ops.append(
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, True, 0, 1, 12, 10, 4),
            "addr": BASE + 0xE00,
        }
    )
    ref_tile(True, True, 32, lmul, vl, 4, BASE + 0xE00, 0)

    s1b = await run_stream(
        p1b_ops,
        sew=32,
        lmul=lmul,
        vl=vl,
        altfmt=0b11,
        watch_mask=c_upper_mask,
        mx_res_mask=mx_res_mask,
    )
    dut._log.info(
        "Tile-matrix Phase A2 VLEN %d stats=%s exp_flags=%#x", vlen, s1b, exp_flags2
    )
    assert s1b["flags_or"] == exp_flags2, (s1b["flags_or"], exp_flags2)
    assert s1b["flag_pulses"] == (1 if exp_flags2 else 0), s1b
    if h.early_load:
        assert s1b["op_overlap"] > 0 and s1b["op_conflict_hold"] > 0, s1b
    for off in range(mem_size):
        assert h.mem[BASE + off] == mem[BASE + off], (
            f"Phase A2 VLEN={vlen} +{off:#x}: {h.mem[BASE + off]:#x} != {mem[BASE + off]:#x}"
        )

    # Phase B: Masked tile stores immediately after matrix op overwriting v0.
    p2_ops: list[dict[str, Any]] = [
        {"kind": "arith", "insn": enc_vmv_vx(0), "scalar": 0x5555_5555}
    ]
    for g in range(lmul):
        regs[g] = make_word_pattern(vlen, 0x5555_5555)
    p2_alt = 0b10 if profile.integer else 0b11
    p2_ops.append({"kind": "matrix", "insn": matrix_word(op2, 0, c_hi, c_hi + 2)})
    if profile.integer:
        # altfmt = {altB=1 (unsigned), altA=0 (signed)}
        int_gemm(regs, vlen, lmul, 4, vl, True, False, c_hi, c_hi + 2, 0)
    else:
        bf16_gemm(regs, vlen, lmul, vl, 0, c_hi, c_hi + 2, 0)
    for trans, off in ((False, 0x1000), (True, 0x1400)):
        p2_ops.append(
            {
                "kind": "vmem",
                "store": True,
                "insn": tile_word(True, trans, 0, 0, 11, 10, c_hi),
                "addr": BASE + off,
            }
        )
        ref_tile(True, trans, 32, lmul, vl, c_hi, BASE + off, 5, vm=0)
    await run_stream(p2_ops, sew=32, lmul=lmul, vl=vl, altfmt=p2_alt)
    for off in range(mem_size):
        assert h.mem[BASE + off] == mem[BASE + off], (
            f"Phase B VLEN={vlen} +{off:#x}: {h.mem[BASE + off]:#x} != {mem[BASE + off]:#x}"
        )

    # Phase C: Full-footprint e8,m8 (vl=VLEN, element 511 at VLEN 512) boundary-masked
    # non-linear and transposed tile transfers through vec_head_mmu + vec_vmu, plus e8,m1
    # linear-span tile load/store. Initialize v8..v23 cleanly via fast linear vle32.v first.
    await run_stream(
        [
            {
                "kind": "vmem",
                "store": False,
                "insn": enc_vle32(8),
                "addr": BASE + 0x200,
            },
            {
                "kind": "vmem",
                "store": False,
                "insn": enc_vle32(16),
                "addr": BASE + 0x400,
            },
        ],
        sew=32,
        lmul=8,
        vl=8 * m_rows,
        altfmt=0,
    )
    for reg_base, mem_off in ((8, 0x200), (16, 0x400)):
        for g in range(8):
            raw = bytes(mem[BASE + mem_off + g * vbytes + bi] for bi in range(vbytes))
            regs[reg_base + g] = int.from_bytes(raw, "little")
    await run_stream(
        [{"kind": "vmem", "store": False, "insn": enc_vle32(0), "addr": BASE + 0x1F00}],
        sew=32,
        lmul=1,
        vl=m_rows,
        altfmt=0,
    )
    regs[0] = mask_val
    # e8,m1 linear-span vmtl.v / vmts.v (lambda=4).
    vl_e8m1 = vbytes
    p3_lin: list[dict[str, Any]] = [
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 1, 12, 10, 6),
            "addr": BASE + 0x000,
        },
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, False, 0, 1, 12, 10, 6),
            "addr": BASE + 0x1700,
        },
    ]
    ref_tile(False, False, 8, 1, vl_e8m1, 6, BASE + 0x000, 0, vm=1)
    ref_tile(True, False, 8, 1, vl_e8m1, 6, BASE + 0x1700, 0, vm=1)
    await run_stream(p3_lin, sew=8, lmul=1, vl=vl_e8m1, altfmt=0)

    # e8,m8 boundary-masked vmtl/vmts/vmttl/vmtts through element VLEN - 1 (511 at VLEN 512).
    p3_ops: list[dict[str, Any]] = [
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, False, 0, 0, 11, 10, 8),
            "addr": BASE + 0x000,
        },
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, False, 0, 0, 11, 10, 8),
            "addr": BASE + 0x1800,
        },
        {
            "kind": "vmem",
            "store": False,
            "insn": tile_word(False, True, 0, 0, 11, 10, 16),
            "addr": BASE + 0x000,
        },
        {
            "kind": "vmem",
            "store": True,
            "insn": tile_word(True, True, 0, 0, 11, 10, 16),
            "addr": BASE + 0x1C00,
        },
    ]
    ref_tile(False, False, 8, 8, vl_e8m8, 8, BASE + 0x000, 5, vm=0)
    ref_tile(True, False, 8, 8, vl_e8m8, 8, BASE + 0x1800, 5, vm=0)
    ref_tile(False, True, 8, 8, vl_e8m8, 16, BASE + 0x000, 5, vm=0)
    ref_tile(True, True, 8, 8, vl_e8m8, 16, BASE + 0x1C00, 5, vm=0)
    await run_stream(p3_ops, sew=8, lmul=8, vl=vl_e8m8, altfmt=0)
    # Dump v8..v15 and v16..v23 via fast linear vse32.v to verify undisturbed inactive bytes too.
    await run_stream(
        [
            {"kind": "vmem", "store": True, "insn": enc_vse32(8), "addr": BASE + 0x800},
            {
                "kind": "vmem",
                "store": True,
                "insn": enc_vse32(16),
                "addr": BASE + 0xA00,
            },
        ],
        sew=32,
        lmul=8,
        vl=8 * m_rows,
        altfmt=0,
    )
    for reg_base, mem_off in ((8, 0x800), (16, 0xA00)):
        for g in range(8):
            raw = regs[reg_base + g].to_bytes(vbytes, "little")
            for bi in range(vbytes):
                mem[BASE + mem_off + g * vbytes + bi] = raw[bi]
    for off in range(mem_size):
        assert h.mem[BASE + off] == mem[BASE + off], (
            f"Phase C VLEN={vlen} +{off:#x}: {h.mem[BASE + off]:#x} != {mem[BASE + off]:#x}"
        )


@cocotb.test()
async def vec_unit_matrix_handoffs(dut: Any) -> None:
    """Exercise both sides of a matrix grant with real producers and consumers."""
    from .test_vec_unit_memorder import BASE, FpDivide, Harness, Op, initial_memory

    e = dut.u_engine
    vlen = len(e.o_xr_data)
    profile = ZvvmProfile.from_runner(
        os.environ,
        os.environ.get("FROST_VERILATOR_EXTRA_ARGS", ""),
        vector=True,
        vlen=vlen,
    )
    if not (profile.integer and profile.bf16):
        return
    rows, width = vlen // 32, vlen // 8
    vd = max(8, rows)
    high = vd + rows - 1
    c_mask = ((1 << rows) - 1) << vd
    ab_mask = (1 << 4) | 1
    full = (1 << width) - 1
    lo = (1 << (width // 2)) - 1
    feed: list[int] = []
    writes: list[tuple[int, int]] = []

    class Mixed(Harness):
        def observe(self) -> None:
            fp = e.u_fp_exec
            fx = e.u_int_exec
            self.note("split_divide", int(fp.iter_done_q.value) in (1, 2))
            self.note("four_lanes", int(fp.lane_launch.value) == 15)
            if fx.fx_valid_q.value:
                self.note("packed", int(fx.fx_be_q.value).bit_count() > 4)
            if dut.pop_mx_exec.value:
                assert dut.eng_idle.value and not dut.pair_fp_q.value
                self.note("matrix", True)
            if int(e.u_crypto_exec.valid_q.value) & 1:
                feed.append(self.cycle)
            if dut.o_fp_flags_valid.value:
                assert int(dut.o_csr_pending.value) & 2
                self.note("inexact", bool(int(dut.o_fp_flags.value) & 1))
            if dut.o_vxsat_set.value:
                assert int(dut.o_csr_pending.value) & 1
                self.note("saturated", True)
            if not e.mx_busy_q.value:
                return
            # Neither dot overlap nor a forwarding tap may release A or B.
            assert not (dut.pop.value or dut.pair_fp_q.value or dut.dot_owned_q.value)
            assert int(dut.arith_res_rd.value) & ab_mask == ab_mask
            assert int(dut.arith_res_wr.value) & c_mask == c_mask
            assert e.fp_idle.value and e.crypto_idle.value and e.int_exec_idle.value
            assert int(e.rf_we.value) & 1 == int(e.mx_we.value)
            if e.mx_we.value:
                writes.append((int(e.rf_waddr.value) & 31, int(e.rf_wbe.value) & full))
            if dut.vmu_xw_en.value:
                assert not ((1 << int(dut.vmu_xw_addr.value)) & (ab_mask | c_mask))

    Clock(dut.i_clk, 10, unit="ns").start()
    for bf16 in (False, True):
        rng = random.Random(0xA8B4 + int(bf16))
        mem = initial_memory(rng)
        for lane in range(rows):
            divisor = 0x40400000 if lane % 2 else 0x40000000
            mem.update(enumerate(divisor.to_bytes(4, "little"), BASE + 4 * lane))
        h = Mixed(dut, rng, mem)
        fmt = 3 if bf16 else 0
        h.bench.state["i_altfmt"] = fmt
        await h.bench.reset()
        feed.clear()
        writes.clear()
        mx = Op("vfwmmacc.vv" if bf16 else "vqmmacc.vv", vd, 0, 4, scalar=fmt)
        # Keep every source and destination defined, including old C. Store
        # snapshots before reusing registers so later writers cannot hide loss.
        program = [Op("vle", r, addr=BASE + 64 * r) for r in range(32)]
        if bf16:
            program += [
                Op("vmv", 2, scalar=0x3F800000),
                Op("vmv", 4, scalar=0x3F803F80),
                *(Op("vmv", r, scalar=0) for r in range(vd, high + 1)),
                # Exact and inexact lanes return at different times. Consume
                # the last lane as well as the first, then overwrite A.
                FpDivide("vfdiv_mixed", vd=0, vs2=2, vs1=0),
                mx,
                Op("vfadd", 0, 2, high),
                Op("vfmacc", vd, 0, 2),
                mx,
                Op("vfadd", 4, 2, vd),
                Op("vse", 4, addr=BASE + 0x1800),
            ]
        else:
            program += [
                Op("vmul", 0, 1, 2),
                mx,
                Op("vmacc", 4, high, 2),
                Op("vdot4a", vd, 4, 0),
                mx,
                Op("vsaddu", 0, vs2=vd, scalar=0xFFFFFFFF),
                mx,
                Op("vadd", 4, vs2=high, scalar=17),
                Op("vse", 4, addr=BASE + 0x1800),
            ]
        # Queue dependent element groups behind a complete tile. Only the
        # AES and GHASH/SHA producers can supply the S=2 and S=4 taps.
        program += [
            mx,
            Op("vaesem.vv", vd, vs2=high),
            Op("vaesem.vv", vd, vs2=6),
            Op("vghsh", 4, vd, 7),
            Op("vaesem.vv", 0, vs2=4),
            mx,
            Op("vsha2cl", vd, 7, 6),
            Op("vaesem.vv", 4, vs2=vd),
            mx,
            Op("vle", 0, addr=BASE + 0x1000),
            Op("vle", 4, addr=BASE + 0x1100),
            Op("vse", high, addr=BASE + 0x1900),
        ]
        program += [Op("vse", r, addr=BASE + 0x2000 + 64 * r) for r in range(32)]
        await h.run(program)
        grants = program.count(mx)
        masks = [lo, full ^ lo] if bf16 else [full]
        gaps = [b - a for a, b in zip(feed, feed[1:])]
        dut._log.info("Matrix handoff %s gaps %s events %s", mx.kind, gaps, h.events)
        assert h.events["matrix"] == grants
        assert writes == [(r, m) for r in range(vd, high + 1) for m in masks] * grants
        if bf16:
            assert h.events["inexact"] and h.events["split_divide"]
            if len(e.u_fp_exec.lane_launch) == 4:
                assert h.events["four_lanes"]
        else:
            assert h.events["saturated"] and h.events["packed"]
        if vlen == 512:
            # Four element groups span two crypto beats per instruction.
            assert len(feed) == 12 and gaps[::2] == [1] * 6, feed
            # Measure from first beat to first beat for each operation.
            gaps = [b - a for a, b in zip(feed[::2], feed[2::2])]
        assert gaps[:3] == [2, 2, 4] and gaps[4:] == [4], gaps
