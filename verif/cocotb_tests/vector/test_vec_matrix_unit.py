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

"""Integration test for Zvvm integer matrix multiply inside vec_unit.

Exercises ROB head service (group_fast and X_WAIT), i_altfmt capture into
o_vtox_complete.value / VIQ scalar slot, VL divisibility and vstart != 0 head
traps, VL = 0 no-op, full EMUL_C C-tile reservation hazard against an
immediately following off-head vmv.x.s on the highest C column register, and
multi-op altfmt isolation at VLEN 128 and 256.
"""

import random
import sys
from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, Timer

_VERIF_ROOT = str(Path(__file__).resolve().parents[2])
if _VERIF_ROOT not in sys.path:
    sys.path.insert(0, _VERIF_ROOT)

from models.zvvm_ref import int_gemm, matrix_dispatch_illegal, matrix_word  # noqa: E402

from .test_vec_unit_offhead import (  # noqa: E402
    ROB_DEPTH,
    enc_vmv_vx,
    enc_vmv_xs,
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
        sample = {
            "comp": comp,
            "o_idle": int(dut.o_idle.value),
            "o_fp_flags_valid": int(dut.o_fp_flags_valid.value),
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

    async def wait_idle(self, limit: int = 300) -> None:
        """Advance clock until vec_unit reports idle or fail after limit cycles."""
        for _ in range(limit):
            s = await self.tick()
            assert s["o_fp_flags_valid"] == 0
            if s["o_idle"]:
                return
        raise AssertionError("vec_unit did not return idle")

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
        vstart: int = 0,
        expect_trap: bool = False,
        wait_for_idle: bool = True,
    ) -> dict[str, int]:
        """Allocate, head-service, and retire a matrix op through vec_unit."""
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
            assert s["o_fp_flags_valid"] == 0
            if s["comp"]["valid"] and s["comp"]["tag"] == t:
                comp = s["comp"]
                break
        assert comp is not None, "matrix head service did not complete"

        if expect_trap:
            assert comp["exception"] == 1, f"expected trap, got {comp}"
            assert comp["exc_cause"] == 2, f"expected cause 2, got {comp}"
            # Retire trapping instruction (commit with exception=1 -> no VIQ push).
            await self.tick(
                i_commit_valid=1,
                i_commit_tag=t,
                i_commit_exception=1,
                i_commit_value=comp["value"],
            )
            self.state["i_rob_empty"] = 1
            if wait_for_idle:
                await self.wait_idle()
            return comp

        assert comp["exception"] == 0, f"unexpected trap: {comp}"
        assert comp["value"] == altfmt, (
            f"head service captured altfmt {comp['value']:#x}, want {altfmt:#x}"
        )
        # Retire non-trapping matrix instruction into VIQ.
        await self.tick(
            i_commit_valid=1,
            i_commit_tag=t,
            i_commit_exception=0,
            i_commit_value=comp["value"],
        )
        self.state["i_rob_empty"] = 1
        if wait_for_idle:
            await self.wait_idle()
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
        for _ in range(250):
            s = await self.tick()
            assert s["o_fp_flags_valid"] == 0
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
            i_alloc_insn=enc_vmv_vx(24),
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
    bench: MatrixUnitBench, *, insn: int, altfmt: int, c: int, want: list[int]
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
        await bench.wait_idle()
    bench.dut._log.info(
        "Matrix flush offsets before commit %d, after commit %d", cut + 1, cycles
    )


@cocotb.test()
async def vec_unit_matrix_flow_and_hazards(dut: Any) -> None:
    """Test head service, altfmt capture, traps, VL=0, and C-tile reservation."""
    bench = MatrixUnitBench(dut)
    await bench.reset()
    vlen = bench.vlen
    m_rows = bench.m_rows
    await check_fast_head(bench, "vqmmacc.vv")
    rng = random.Random(9041 + vlen)

    # 1. Initialize registers with known 32-bit patterns via vmv.v.x.
    ref = [0] * 32
    for r in range(32):
        w = rng.getrandbits(32)
        await bench.init_reg_via_vmv(r, w)
        ref[r] = make_word_pattern(vlen, w)
    await bench.wait_idle()

    # 2. Read the last column immediately, while a matrix with LMUL 1
    #    still has all M accumulator registers reserved.
    vd = m_rows  # v8 at VLEN=256, v4 at VLEN=128
    vs1 = 2
    vs2 = 3
    high_c = vd + m_rows - 1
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
        altfmt=2,  # SU: signed A, unsigned B
        wait_for_idle=False,
    )
    got_high = await bench.read_elem0_via_vmv_xs(high_c)
    want_high = ref[high_c] & 0xFFFFFFFF
    assert got_high == want_high, (
        f"C-tile reservation hazard on v{high_c}: got {got_high:#010x}, want {want_high:#010x}"
    )
    await bench.wait_idle()

    # 3. Sample all three integer opcodes and all four signedness modes.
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
            got = await bench.read_elem0_via_vmv_xs(vd + col)
            want = ref[vd + col] & 0xFFFFFFFF
            assert got == want, (
                f"{op} alt={altfmt} lmul={lmul} n={n_cols} col={col}: "
                f"got {got:#010x} want {want:#010x}"
            )

    # 4. VL = 0 is a legal no-op: no trap, VRF completely undisturbed.
    await bench.run_matrix_op(
        insn=matrix_word("vqmmacc.vv", vd, 0, 4 if m_rows == 8 else 8),
        lmul_code=2,
        vl=0,
        altfmt=3,
        expect_trap=False,
        wait_for_idle=True,
    )
    for col in range(m_rows):
        assert await bench.read_elem0_via_vmv_xs(vd + col) == (
            ref[vd + col] & 0xFFFFFFFF
        )

    # 5. VL not divisible by LMUL (LMUL=4, VL=2) traps at head (cause 2), VRF untouched.
    await bench.run_matrix_op(
        insn=matrix_word("vqmmacc.vv", vd, 0, 4 if m_rows == 8 else 8),
        lmul_code=2,
        vl=2,
        altfmt=0,
        expect_trap=True,
        wait_for_idle=True,
    )
    for col in range(m_rows):
        assert await bench.read_elem0_via_vmv_xs(vd + col) == (
            ref[vd + col] & 0xFFFFFFFF
        )

    # 6. vstart != 0 traps at head (cause 2), VRF untouched.
    await bench.run_matrix_op(
        insn=matrix_word("vwmmacc.vv", vd, 0, 2),
        lmul_code=0,
        vl=m_rows,
        altfmt=0,
        vstart=1,
        expect_trap=True,
        wait_for_idle=True,
    )
    for col in range(m_rows):
        assert await bench.read_elem0_via_vmv_xs(vd + col) == (
            ref[vd + col] & 0xFFFFFFFF
        )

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

    dut._log.info(f"Passed vec_unit matrix integration at VLEN={vlen}")


@cocotb.test()
async def vec_unit_matrix_memory_order(dut: Any) -> None:
    """Keep all of A, B and C reserved through asynchronous memory traffic."""
    from .test_vec_unit_memorder import BASE, Harness, Op, initial_memory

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
                    assert int(dut.vmu_xw_addr.value) >= 16
                if dut.vmu_accept.value and dut.vmem_desc_is_store_q.value:
                    # Stores may read A or B. Only C is being written.
                    src = int(dut.vmem_desc_vd_vs3_q.value)
                    assert src < 8 or src >= 8 + self.vlen // 32

    Clock(dut.i_clk, 10, unit="ns").start()
    forms: list[tuple[str, int]] = []
    forms.append(("vqmmacc.vv", 0))
    assert forms
    for kind, fmt in forms:
        rng = random.Random(0xACCE55 + fmt)
        h = MatrixTraffic(dut, rng, initial_memory(rng))
        h.bench.state["i_altfmt"] = fmt
        await h.bench.reset()
        # LMUL 4. A occupies v0..3, B v4..7 and C starts at v8.
        # Touch both ends of C. Independent loads into v20 may pass.
        high = 8 + h.vlen // 32 - 4
        mx = Op(kind, 8, 0, 4, scalar=fmt)
        ops = [Op("vmv", r, scalar=0x3F803F80) for r in range(0, 16, 4)]
        for i, reg in enumerate((0, 4, 8, high)):
            ops.extend(
                (
                    Op("vle", reg, addr=BASE + 256 * i),
                    mx,
                    Op("vse", high, addr=BASE + 0x1000 + 256 * i),
                    mx,
                    Op("vle", reg, addr=BASE + 0x400 + 256 * i),
                    Op("vse", reg, addr=BASE + 0x1400 + 256 * i),
                    mx,
                    Op("vle", 20, addr=BASE + 0x800 + 256 * i),
                    Op("vse", 20, addr=BASE + 0x1800 + 256 * i),
                )
            )
        ops.extend(Op("vse", r, addr=BASE + 0x2000 + 64 * r) for r in range(0, 16, 4))
        await h.run(ops, lmul=4)
        dut._log.info("Matrix memory order %s VLEN %d %s", kind, h.vlen, h.events)
        assert h.events.get("matrix") == 12
        if h.early_load:
            assert h.events.get("early") and h.events.get("concurrent")
