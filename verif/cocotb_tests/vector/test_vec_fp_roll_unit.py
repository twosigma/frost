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

"""Commit through vec_unit, check all register masks and survive redirects."""

import hashlib
import random
from collections import deque

from typing import Any
import cocotb
from cocotb.clock import Clock
from cocotb_tests.vector.test_vec_unit_offhead import (
    VecUnitBench,
    make_vtype,
    enc_vfmv_fs,
    enc_vle32,
)
from .test_vec_fp_rolling import (
    Op,
    Record,
    Model,
    enabled_bytes,
    read,
    emit,
    scalar,
    STREAM,
    geometry,
    MASK64,
    VLEN,
    FP32_PER_REG,
)


@cocotb.test()
async def committed_streams(dut: Any) -> None:
    """Keep both committed owners and their physical writes through younger flushes."""
    dut.i_clk.value = 0
    dut.i_rst.value = 1
    Clock(dut.i_clk, 10, unit="ns").start(start_high=False)
    fp = dut.u_engine.u_fp_exec
    lanes_cfg = read(fp.LANES)
    rolling_cfg = bool(read(fp.Rolling))
    for case in (
        "second_word",
        "partial_word",
        "short_mask",
        "full_flush",
        "partial_flush",
        "fp64_single_flush",
    ):
        b = VecUnitBench(dut)
        await b.reset()
        model = Model(VLEN)
        if case == "fp64_single_flush":
            seq = [
                Op("macc", sew=64, lm=4, vl=2 * FP32_PER_REG, vd=16, vs2=8, vs1=4),
                Op(
                    "macc", sew=64, lm=4, vl=2 * FP32_PER_REG, vd=24, vs2=8, vs1=4, rm=3
                ),
            ]
            data = {i: 0 for i in range(4, 32)}
            data.update(
                {
                    4: 0x3FF00000,
                    5: 0x40000000,
                    8: 0x3FF80000,
                    9: 0x40080000,
                    16: 0x3FE00000,
                    24: 0x40100000,
                }
            )
        elif not case.endswith("flush"):
            seq = [
                Op("add", sew=32, vl=FP32_PER_REG, vd=9, vs2=2, vs1=3),
                Op(
                    "add",
                    sew=32,
                    lm=2,
                    vl={
                        "second_word": 2 * FP32_PER_REG,
                        "partial_word": FP32_PER_REG + 1,
                        "short_mask": FP32_PER_REG,
                    }[case],
                    vd=16,
                    vs2=8,
                    vs1=4,
                ),
            ]
            data = {2: 0x3F800000, 3: 0x3F800000, 4: 0, 5: 0, 8: 0, 9: 0, 16: 0, 17: 0}
        else:
            seq = [
                Op(
                    "wmacc",
                    sew=16,
                    lm=4,
                    vl=6 * FP32_PER_REG,
                    vd=16,
                    vs2=8,
                    vm=0,
                    scalar_form=True,
                    scalar=0xFFFFFFFFFFFF4000,
                ),
                Op(
                    "wmacc",
                    sew=16,
                    lm=4,
                    vl=5 * FP32_PER_REG,
                    vd=24,
                    vs2=8,
                    vm=0,
                    scalar_form=True,
                    scalar=0xFFFFFFFFFFFF4200,
                    rm=3,
                ),
            ]
            data = {i: 0 for i in range(16, 32)}
            data.update(
                {
                    0: 0xA51A5D5F,
                    8: 0x3C003C00,
                    9: 0x40004000,
                    10: 0x42004200,
                    11: 0x44004400,
                    21: 0x7F800001,
                    22: 0x40000000,
                    23: 0x40800000,
                }
            )
        for reg, val in data.items():
            await b.write_vreg_splat(reg, val, sew=32)
            model.regs[reg] = sum(val << (32 * k) for k in range(FP32_PER_REG))

        def vt(op: Op) -> int:
            return make_vtype(op.sew, int(op.lm).bit_length() - 1)

        physical = model.regs.copy()
        refs = [
            Record(model, op, i, 0, rolling=rolling_cfg, lanes=lanes_cfg)
            for i, op in enumerate(seq)
        ]
        b.set_state(i_head_tag=0, i_rob_empty=0, i_vtype=vt(seq[0]), i_vl=seq[0].vl)
        for tag, op in enumerate(seq):
            await b.tick(
                i_alloc=1,
                i_alloc_tag=tag,
                i_alloc_is_varith=1,
                i_alloc_vtype=vt(op),
                i_alloc_insn=op.pins()["i_insn"],
            )
        # Tag 3 is speculative. Tag 2 redirects while both committed owners drain.
        await b.tick(
            i_alloc=1,
            i_alloc_tag=3,
            i_alloc_is_varith=1,
            i_alloc_vtype=vt(seq[0]),
            i_alloc_insn=seq[0].pins()["i_insn"],
        )
        for tag, op in enumerate(seq):
            await b.tick(
                i_commit_valid=1,
                i_commit_tag=tag,
                i_vtype=vt(op),
                i_vl=op.vl,
                i_commit_value=op.scalar,
                i_frm=op.rm,
                i_head_tag=tag + 1,
            )
            assert read(dut.o_csr_pending) & 2
        pops: list[list[int]] = []
        flags: list[int] = []
        stores: list[tuple[int, int, int]] = []
        redirected = False
        for t in range(240):
            live = read(fp.u_contexts.valid_q)
            if read(dut.pop_fp_exec):
                pins = seq[len(pops)].pins()
                assert pins["i_wr_mask"] == read(dut.e_wr_mask)
                assert pins["i_rw_mask"] == read(dut.e_rw_mask), (
                    case,
                    pins,
                    read(dut.e_rw_mask),
                )
                pops.append([t, read(dut.e_rw_mask), read(dut.e_wr_mask)])
            if live or read(dut.o_fp_flags_valid):
                assert read(dut.o_csr_pending) & 2
            if read(fp.context_done):
                item = refs[len(flags)]
                assert not item.writes and item.owner == read(fp.context_done_id)
                assert item.flags == read(dut.o_fp_flags)
                assert bool(item.flags) == read(dut.o_fp_flags_valid)
                flags.append(item.flags)
            else:
                assert not read(dut.o_fp_flags_valid)
            if read(fp.o_we):
                item = refs[read(fp.stream_context_q)]
                a, be, value = item.writes.popleft()
                assert a == read(fp.o_waddr) and be == read(fp.o_wbe)
                mask = enabled_bytes(be)
                assert not (value ^ read(fp.o_wdata)) & mask
                physical[a] = physical[a] & ~mask | (value & mask)
                stores.append((t, a, be))
            if not redirected and (
                (case.endswith("flush") and live == 3 and read(fp.state) == 15)
                or (not case.endswith("flush") and t == 6)
            ):
                redirected = True
                if case == "partial_flush":
                    await b.tick(i_flush_en=1, i_flush_tag=2)
                else:
                    await b.tick(i_flush_all=1, i_flush_spec=1, i_rob_empty=1)
            else:
                await b.tick(i_rob_empty=int(redirected), i_frm=4)
            if len(flags) == 2 and read(dut.o_idle):
                break
        assert redirected and len(pops) == len(flags) == 2 and physical == model.regs
        for _ in range(5):
            await b.tick()
            assert (
                not read(dut.o_csr_pending)
                and not read(fp.o_we)
                and not read(fp.context_done)
            )
        if not case.endswith("flush"):
            # Four setup clocks, the active beats, final return and write.
            assert (
                pops[1][0] - pops[0][0] == 4 + refs[0].expect_steps() + refs[0].latency
            )
            assert pops[1][1:] == [0x30330, 0x30000]
        elif case == "fp64_single_flush":
            assert pops[0][1:] == [0x000F0FF0, 0x000F0000]
            assert pops[1][1:] == [0x0F000FF0, 0x0F000000]
        else:
            # An independent multiply issues after the last pair. With
            # read-ahead off, skip empty pairs and refill each further
            # live FP32 row via ADDRESS, READ, READ2 and CAPTURE.
            first = refs[0]
            rows = {index // FP32_PER_REG for index in first.expected_beats}
            refill = 0 if rolling_cfg else 4 * (len(rows) - 1)
            # Read-ahead on a two-beat register needs a head start.
            setup = 4 + int(rolling_cfg and FP32_PER_REG == 2 * first.beat_width)
            assert pops[1][0] - pops[0][0] == setup + first.expect_steps() + refill
            assert flags == [0x10, 0]
            assert pops[0][1:] == [0xFF0F01, 0xFF0000]
            assert pops[1][1:] == [0xFF000F01, 0xFF000000]
        check_regs = (
            (16, 17, 24, 25)
            if case == "fp64_single_flush"
            else (16, 17, 21, 22, 23, 24, 28)
            if case.endswith("flush")
            else (16, 17)
        )
        for reg in check_regs:
            val = await b.run_vtox_expect(enc_vfmv_fs(reg), sew=32, vl=8, tag=5)
            assert val == 0xFFFFFFFF00000000 | model.elem(reg, 0, 32), (
                case,
                reg,
                hex(val),
            )
        emit("unit", case=case, pops=pops, flags=flags, writes=stores)


def mixed_op(rng: random.Random, ordinal: int) -> Op:
    """Alternate disjoint writes, true dependences, WAW and in-place operations."""
    name = rng.choice(STREAM + ("nmacc", "cvt20", "wmacc"))
    sew = rng.choice((16, 32))
    aw, dw, _, _ = geometry(name, sew)
    lm = rng.choice((1, 2, 4) if aw != dw else (2, 4, 8))
    vd = rng.choice((16, 24))
    vs2, vs1 = 8, rng.choice((8, 24 if vd == 16 else 16))
    if ordinal % 8 == 2:
        lm, vs2 = 1, 4
    elif ordinal % 8 == 3 and aw == dw:
        vs2 = vd
    elif ordinal % 8 >= 5:
        vs2 = 24 if vd == 16 else 16
    vmax = lm * VLEN // sew
    vl = rng.choice((1, vmax - 1, vmax, rng.randrange(2, vmax + 1)))
    return Op(
        name,
        sew=sew,
        lm=lm,
        vl=vl,
        vs2=vs2,
        vs1=vs1,
        vd=vd,
        scalar_form=not name.startswith("cvt") and bool(rng.getrandbits(1)),
        scalar=scalar(rng, sew) if ordinal % 9 else rng.getrandbits(32),
        vm=rng.randrange(2),
        rm=rng.randrange(5),
    )


@cocotb.test()
async def mixed_retirement(dut: Any) -> None:
    """Check each issued operation, consumed element, response and physical write."""
    dut.i_clk.value = 0
    dut.i_rst.value = 1
    Clock(dut.i_clk, 10, unit="ns").start(start_high=False)
    fp = dut.u_engine.u_fp_exec
    lanes_cfg = read(fp.LANES)
    rolling_cfg = bool(read(fp.Rolling))
    for seed in (1, 7, 37, 257):
        rng = random.Random(seed)
        b = VecUnitBench(dut)
        await b.reset()
        model = Model(VLEN)
        digest = hashlib.sha256()
        for reg in range(32):
            word = 0x9621A507 if not reg else rng.getrandbits(64)
            await b.write_vreg_splat(reg, word)
            model.regs[reg] = sum(word << (64 * i) for i in range(VLEN // 64))
            digest.update(word.to_bytes(8, "little"))
        physical = model.regs.copy()
        modes, shapes = set(), set()
        retired = issued = completed = 0
        active = writes = loads = pressure = flags = 0
        cycle = 0
        for burst in range(128):
            seq = [mixed_op(rng, retired + i) for i in range(8)]
            vt = [
                make_vtype(op.sew, int(op.lm).bit_length() - 1) | rng.randrange(4) << 6
                for op in seq
            ]
            pins = [op.pins() for op in seq]
            sector = rng.getrandbits(256)
            digest.update(sector.to_bytes(32, "little"))
            digest.update(repr((pins, vt)).encode())
            # A real retired load changes a source of operation 2. The two
            # older disjoint streams can proceed before the fabric response.
            b.set_state(
                i_head_tag=0,
                i_rob_empty=0,
                i_vtype=make_vtype(32),
                i_vl=8,
                i_rf_read_data=0x80000100 + burst * 64,
            )
            await b.tick(
                i_alloc=1,
                i_alloc_tag=0,
                i_alloc_is_vload=1,
                i_alloc_is_vmem=1,
                i_alloc_vmt_idx=0,
                i_alloc_insn=enc_vle32(4),
                i_alloc_vtype=make_vtype(32),
            )
            completion = None
            for offset in range(90):
                pulses: dict[str, int] = {}
                if offset < len(seq):
                    pulses.update(
                        i_alloc=1,
                        i_alloc_tag=offset + 1,
                        i_alloc_is_varith=1,
                        i_alloc_insn=pins[offset]["i_insn"],
                        i_alloc_vtype=vt[offset],
                    )
                s = await b.tick(**pulses)
                if s["comp"]["valid"]:
                    assert s["comp"]["tag"] == 0 and not s["comp"]["exception"]
                    completion = offset
                if offset >= 8 and completion is not None and offset > completion:
                    break
            else:
                raise AssertionError(("load not committed", seed, burst))
            await b.tick()
            await b.tick(i_commit_valid=1, i_commit_tag=0, i_head_tag=1)
            model.regs[4] = (model.regs[4] & ~((1 << 256) - 1)) | sector
            response = None
            loaded = False
            head = pop = 0
            current = None
            pending: deque[Record] = deque()
            due: dict[int, tuple[Record, int, int]] = {}
            promised: dict[int, Record] = {}
            for t in range(1400):
                cycle += 1
                where = (seed, burst, issued, t, current.op if current else None)
                if read(dut.vmu_xw_en):
                    assert not loaded and read(dut.vmu_xw_addr) == 4, where
                    assert read(dut.vmu_xw_be) == 0xFFFFFFFF, where
                    assert read(dut.vmu_xw_data) & ((1 << 256) - 1) == sector, where
                    physical[4] = (physical[4] & ~((1 << 256) - 1)) | sector
                    loaded = True
                    loads += 1
                if read(fp.context_done):
                    item = pending.popleft()
                    assert item.owner == read(fp.context_done_id) and item.finished, (
                        where
                    )
                    assert not item.writes and not item.debt, where
                    assert read(dut.o_fp_flags) == item.flags, (
                        where,
                        item.op,
                        item.flags,
                    )
                    assert bool(item.flags) == read(dut.o_fp_flags_valid), where
                    flags |= item.flags
                    completed += 1
                else:
                    assert not read(dut.o_fp_flags_valid), where
                if read(fp.context_busy) or read(dut.o_fp_flags_valid):
                    assert read(dut.o_csr_pending) & 2, where
                if read(fp.o_we):
                    item = promised.pop(t)
                    assert read(fp.stream_context_q) == item.owner, where
                    a, be, val = item.writes.popleft()
                    mask = enabled_bytes(be)
                    assert (read(fp.o_waddr), read(fp.o_wbe)) == (a, be), (where, a, be)
                    assert not (read(fp.o_wdata) ^ val) & mask, (where, a, be)
                    physical[a] = (physical[a] & ~mask) | (val & mask)
                    item.debt -= 1
                    writes += 1
                assert t not in promised, where
                if t in due:
                    item, base, lanes = due.pop(t)
                    assert lanes == read(fp.lane_returns), where
                    width = geometry(item.op.name, item.op.sew)[1]
                    for lane in range(lanes_cfg):
                        if lanes >> lane & 1:
                            idx = base + lane
                            assert (read(fp.lane_results) >> (64 * lane)) & (
                                (1 << width) - 1
                            ) == item.value[idx], (where, idx)
                            assert (
                                read(fp.lane_exceptions) >> (5 * lane)
                            ) & 31 == item.exceptions[idx], (where, idx)
                else:
                    assert not read(fp.lane_returns), where
                if current:
                    assert (
                        read(fp.context_q) == current.owner
                        and read(fp.rm_q) == current.op.rm
                    ), where
                    if read(fp.state) == 15:
                        base = current.expected_beats[current.steps]
                        assert read(fp.idx_q) == base, where
                        lanes = current.active.get(base, 0)
                        assert read(fp.stream_active_q) == lanes, where
                        step = read(fp.stream_step)
                        assert read(fp.lane_launch) == (lanes if step else 0), where
                        current.steps += step
                        if step and lanes:
                            end = t + current.latency
                            assert end not in due, where
                            due[end] = (current, base, lanes)
                            promised[end + 1] = current
                            current.debt += 1
                            for lane in range(lanes_cfg):
                                if not lanes >> lane & 1:
                                    continue
                                a, bval, c = current.operands[base + lane]
                                assert (
                                    read(fp.stream_a_q) >> (64 * lane) & MASK64 == a
                                ), (where, base, lane)
                                if not current.op.name.startswith("cvt"):
                                    assert (
                                        read(fp.stream_b_q) >> (64 * lane) & MASK64
                                        == bval
                                    ), (where, base, lane)
                                if current.op.name in ("macc", "wmacc", "nmacc"):
                                    assert (
                                        read(fp.stream_c_q) >> (64 * lane) & MASK64 == c
                                    ), (where, base, lane)
                                active += 1
                    if read(fp.producer_finish):
                        assert current.steps == current.expect_steps(), where
                        current.finished = True
                        current = None
                if read(dut.pop_fp_exec):
                    assert current is None and pop < head, where
                    op = seq[pop]
                    assert read(dut.e_insn) == pins[pop]["i_insn"], where
                    assert read(dut.e_vtype) == vt[pop] and read(dut.e_frm) == op.rm, (
                        where
                    )
                    assert read(dut.e_vl) == op.vl, where
                    assert read(dut.e_rw_mask) == pins[pop]["i_rw_mask"], (
                        where,
                        op,
                        read(dut.e_rw_mask),
                        pins[pop],
                    )
                    assert read(dut.e_wr_mask) == pins[pop]["i_wr_mask"], where
                    current = Record(
                        model, op, issued, t, rolling=rolling_cfg, lanes=lanes_cfg
                    )
                    pending.append(current)
                    issued += 1
                    pop += 1
                    modes.add(op.rm)
                    shapes.add((op.name, op.sew))
                pulses = {}
                if head < 8 and not read(dut.o_commit_hold):
                    op = seq[head]
                    pulses.update(
                        i_commit_valid=1,
                        i_commit_tag=head + 1,
                        i_vtype=vt[head],
                        i_vl=op.vl,
                        i_frm=op.rm,
                        i_commit_value=op.scalar,
                        i_head_tag=head + 2,
                        i_rob_empty=int(head == 7),
                    )
                    head += 1
                    retired += 1
                elif head < 8:
                    pressure += 1
                if response is not None and response[0] == t:
                    pulses.update(
                        i_lc_resp_valid=1,
                        i_lc_resp_id=response[1],
                        i_lc_resp_data=sector,
                    )
                    response = None
                s = await b.tick(**pulses)
                if s["o_lc_req_valid"]:
                    assert response is None and not s["o_lc_req_write"]
                    response = (t + rng.choice((2, 7, 37, 97)), s["o_lc_req_id"])
                if (
                    completed == retired
                    and head == 8
                    and read(dut.o_idle)
                    and not read(dut.o_csr_pending)
                ):
                    break
            assert loaded and completed == issued == retired and head == pop == 8, (
                where,
                loaded,
                head,
                pop,
                issued,
                completed,
                retired,
                response,
            )
            assert (
                not pending and not due and not promised and not read(dut.o_csr_pending)
            ), where
            assert physical == model.regs, where
            for _ in range(3):
                assert (
                    not read(fp.o_we)
                    and not read(fp.context_done)
                    and not read(dut.o_fp_flags_valid)
                )
                await b.tick()
        assert len(modes) == 5 and len(shapes) == 16 and pressure
        assert retired == 1024 and loads == 128
        emit(
            "retired",
            seed=seed,
            accepted=issued,
            active=active,
            writes=writes,
            loads=loads,
            flags=flags,
            pressure=pressure,
            cycles=cycle,
            digest=digest.hexdigest(),
        )
