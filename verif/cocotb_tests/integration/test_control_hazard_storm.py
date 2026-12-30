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

"""Interrupt sampling, age-selective vector cancellation and misaligned assists."""

from collections import Counter
from typing import Any

import cocotb
from cocotb.handle import Force, Release

from cocotb_tests.integration.test_coherent_cpu_faults import System, literal
from cocotb_tests.integration.test_cpu_top import (
    DATA,
    MTVEC,
    STVEC,
    addi,
    csr,
    load,
    store,
    write_csr,
)
from cocotb_tests.tomasulo.dispatch.dispatch_interface import unpack_rob_alloc_req
from cocotb_tests.vector.test_vec_unit_offhead import (
    MASK64,
    OV_CAP_MV,
    OV_CHK,
    OV_IDLE,
    OV_OUT,
    OV_RD0,
    OV_REDUCE,
    OV_ST1,
    OV_ST2,
    enc_vcpop_m,
    enc_vmv_vx,
    enc_vmv_xs,
    enc_vse32,
)
from encoders.instruction_encode import enc_b, enc_i, enc_lui, enc_mret, enc_r

NOP = addi(0, 0, 0)
SPIN = 0x6F
VS_DIRTY = 0x600
VSET32 = 0xC1047057  # vsetivli zero,8,e32,m1,tu,mu
IRQ = 1 << 63
STI, LCOFI = 1 << 5, 1 << 13


def _report(*regs: int) -> list[int]:
    """Expose architectural register values as ordered Device writes."""
    return [store(reg, 1, 8 * i, 3) for i, reg in enumerate(regs)] + [SPIN]


async def _check_report(s: System, *expected: int) -> None:
    await s.until_write(s.device_base + 8 * (len(expected) - 1), timeout=2000)
    assert [(addr, value) for _, addr, value in s.effects if addr < DATA] == [
        (s.device_base + 8 * i, value) for i, value in enumerate(expected)
    ]


def _vv(funct6: int, vd: int, vs2: int, vs1: int, *, fp: bool = False) -> int:
    return (
        (funct6 << 26)
        | (1 << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (int(fp) << 12)
        | (vd << 7)
        | 0x57
    )


async def _timer_trial(
    dut: Any, preload: int, offset: int | None, *, stie: bool = True
) -> int:
    s = System(dut)
    s.always_ready = True
    s.write_latency = 1
    s.read_latency[DATA] = 320
    entry = 0x1800
    enables = STI | LCOFI if stie else LCOFI
    s.program(
        [
            enc_lui(1, s.device_base >> 12),
            *literal(10, DATA),
            *literal(2, 1 << 63),
            csr(0, 2, 0x30A),  # menvcfg.STCE
            *write_csr(0x306, 2),  # mcounteren.TM
            *write_csr(0x303, STI | LCOFI),
            *write_csr(0x105, STVEC),
            *write_csr(0x341, entry),
            *write_csr(0x300, 0x6802 | VS_DIRTY),  # FS Dirty, MPP=S, SIE
            *write_csr(0x323, 0x140),  # mhpmevent3 counts SQ_COMMITTED_PENDING
            addi(2, 0, preload),
            csr(0, 2, 0xB03),
            enc_mret(),
        ]
    )
    # The cold head miss pins the eight L1D store records. Use different
    # lines so the next four stores also occupy distinct write-buffer entries.
    body = [
        *write_csr(0x104, enables),
        VSET32,
        enc_lui(2, 0x40000),
        enc_vmv_vx(2, 2),  # 2.0
        enc_lui(3, 0x40400),
        enc_vmv_vx(3, 3),  # 3.0
        *(addi(i, 0, 0x150 + i) for i in range(11, 15)),
        *(store(2, 10, 64 * i, 3) for i in range(8)),
        *(store(11 + i, 10, 512 + 64 * i, 3) for i in range(4)),
        *([NOP] * 24),  # Let the SQ hand all four stores to the buffer.
        _vv(0x20, 6, 2, 3, fp=True),  # vfdiv.vv, 2/3 raises NX
        _vv(0x21, 7, 2, 2),  # vsadd.vv, 0x40000000 twice saturates
        csr(0, 0, 0x14D),  # stimecmp = 0
    ]
    resume = entry + 4 * len(body)
    s.program([*body, SPIN], entry)
    s.program(
        [
            csr(4, 0, 0x142, 2),  # scause
            csr(5, 0, 0x141, 2),  # sepc
            csr(6, 0, 1, 2),  # fflags
            csr(7, 0, 9, 2),  # vxsat
            *_report(4, 5, 6, 7),
        ],
        STVEC,
    )
    await s.reset()
    await s.start_with_memory()
    cpu = dut.hart.cpu_inst
    file = cpu.csr_file_inst
    unit = cpu.gen_vector_unit.u_vec_unit
    wb = cpu.u_tomasulo.gen_store_wbuf.u_wbuf
    l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
    count = write = pending = take = 0
    burst = [DATA + 512 + 64 * i for i in range(4)]
    buffered: list[int] = []
    drained: list[int] = []
    flags: list[tuple[int, int]] = []
    sat: list[int] = []

    def observe() -> None:
        nonlocal count, write, pending, take
        cycle = s.cycle
        if wb.absorb.value and int(wb.i_sq_write_addr.value) in burst:
            buffered.append(int(wb.i_sq_write_addr.value))
        if wb.o_drain_write.value and int(wb.o_drain_addr.value) in burst:
            drained.append(int(wb.o_drain_addr.value))
        if unit.o_fp_flags_valid.value:
            flags.append((cycle, int(unit.o_fp_flags.value)))
        if unit.o_vxsat_set.value:
            sat.append(cycle)
            assert (
                int(unit.u_engine.aux_we.value),
                int(unit.u_engine.aux_waddr.value),
                int(unit.u_engine.aux_wbe.value),
                int(unit.u_engine.aux_wdata.value),
            ) == (1, 7, 0xFFFF_FFFF, sum(0x7FFF_FFFF << (32 * i) for i in range(8)))
        if file.mip_lcofip.value and not pending:
            pending = cycle
            assert int(file.hpm_of.value) == 1
        if cpu.stimecmp_write.value:
            assert not write and int(cpu.csr_priv.value) == 1
            write = cycle
            count = int(file.mhpmcounter.value) & MASK64
            assert buffered == burst and not drained
            assert int(wb.o_count.value) == 4 and not wb.i_l1d_store_ready.value
            assert int(l1d.store_count.value) == 8
            assert any(
                addr == DATA and op == "read" and cycle < start + s.read_latency[DATA]
                for start, op, addr, *_ in s.transactions
            )
            assert (
                int(cpu.csr_mie.value) == enables and cpu.csr_sstatus_sie_direct.value
            )
        if write and 1 <= cycle - write <= 3:
            delta = cycle - write
            assert int(cpu.csr_irq_extra_sample_q.value) == (delta == 1), (
                f"csr_irq_extra_sample_q at stimecmp+{delta}"
            )
            assert int(cpu.csr_irq_update_q.value) == (delta <= 2), (
                f"csr_irq_update_q at stimecmp+{delta}"
            )
            assert int(file.stimecmp_pending_q.value) == (delta >= 2)
        if cpu.trap_taken.value:
            assert write and not take and cpu.trap_unit_inst.o_trap_save_s.value, (
                cycle,
                int(cpu.trap_cause_internal.value),
                hex(int(cpu.trap_pc_internal.value)),
            )
            assert not wb.o_count.value and cpu.sq_committed_empty_for_trap.value
            assert file.stimecmp_pending_q.value
            assert bool(cpu.csr_lcof_pending.value) == (offset is not None)
            assert drained == burst
            take = cycle

    s.before_edge = observe
    # Within the supervisor file STI outranks LCOFI. Masking only STIE
    # leaves the overflow as the winning source with STIP pending.
    cause = 5 if stie else 13
    await _check_report(s, IRQ | cause, resume, 1, 1)
    s.before_edge = None
    assert 3 <= take - write <= 800, (write, take)
    # All eight saturating words share one packed 256-bit beat.
    assert [value for _, value in flags] == [1] and len(sat) == 1, (flags, sat)
    assert write < flags[0][0] < take and write < sat[0] < take
    if offset is not None:
        assert pending - write == offset and pending < take, (offset, write, pending)
    for i, addr in enumerate(burst):
        assert await s.dma(addr) == 0x15B + i
    dut._log.info(
        "stimecmp=%d LCOFIP=%d save=%d scause=%#x sepc=%#x",
        write,
        pending,
        take,
        IRQ | cause,
        resume,
    )
    return count


@cocotb.test()
async def stimecmp_refresh_with_wbuf_lcofi_and_vec_fp_drain(dut: Any) -> None:
    """Check both refresh cycles and the supervisor save after the drain."""
    # Replay the same program with HPM3 near wrap. LCOFIP follows the
    # registered overflow request by one cycle.
    count = await _timer_trial(dut, 0, None)
    assert 1 < count < 2040
    for offset in range(9):
        await _timer_trial(dut, -(count - 1 + offset), offset)
    await _timer_trial(dut, -(count - 1), 0, stie=False)


OV_NAMES = {
    OV_CHK: "OV_CHK",
    OV_RD0: "OV_RD0",
    OV_CAP_MV: "OV_CAP_MV",
    OV_ST1: "OV_ST1",
    OV_ST2: "OV_ST2",
    OV_REDUCE: "OV_REDUCE",
    OV_OUT: "OV_OUT",
}


async def _branch_trial(
    dut: Any, gap: int, shift: int, producer: int, move_first: bool, hits: Counter[str]
) -> None:
    s = System(dut)
    s.fast_axi = True
    # Use distinct branch PCs so a trained exit cannot predict the next sweep.
    s.boot += 0x200 * (shift + producer + int(move_first))
    cpu = dut.hart.cpu_inst
    unit = cpu.gen_vector_unit.u_vec_unit
    pop = enc_vcpop_m(8, rd=20, vm=0)
    move = enc_vmv_xs(8, 21)
    older = enc_vmv_xs(4, 19)
    setup = [
        enc_lui(1, s.device_base >> 12),
        *write_csr(0x300, VS_DIRTY),
        VSET32,
        addi(2, 0, 21),
        enc_vmv_vx(2, 2),
        _vv(0, 4, 2, 2),
        _vv(0, 8, 2, 2),
        addi(2, 0, 0xA6),
        enc_vmv_vx(0, 2),
        addi(11, 0, 7),
        addi(9, 0, 1),
        enc_i(shift, 9, 1, 9),  # slli
        addi(14, 0, (1 << shift) // 3),
    ]
    # Divide the same power of two by 6, 5, 4, 3 so the exit iteration divides
    # by non-power-of-two 3 and varies latency with shift. Only the last
    # quotient matches x14. Its predicted target is the start of the loop.
    loop = [
        *([NOP] * gap),
        *([move, pop] if move_first else [pop, move]),
        addi(19, 0, 0),
        addi(20, 0, 0x320),
        addi(21, 0, 0x321),
        addi(11, 11, -1),
        csr(0, 11, 0x340),
        enc_r(1, 11, 9, 4, 12),  # div x12,x9,x11
        *([_vv(0, producer, 2, 2)] if producer else []),
        older,
    ]
    branch = s.boot + 4 * (len(setup) + len(loop))
    s.program([*setup, *loop, enc_b(14, 12, 1, -4 * len(loop)), *_report(19, 20, 21)])
    await s.reset()
    redirect = tag = 0
    killed = OV_IDLE
    retired = 0
    owners: dict[int, int] = {}

    def observe() -> None:
        nonlocal redirect, tag, killed, retired
        retired += s.committed_pcs().count(branch)
        assert not cpu.trap_taken.value
        if unit.i_alloc.value:
            owners[int(unit.i_alloc_tag.value)] = int(unit.i_alloc_insn.value)
        if (
            cpu.early_mispredict_active.value
            and int(cpu.early_mispredict_pc.value) == branch
            and int(cpu.early_mispredict_redirect_pc.value) == branch + 4
        ):
            assert not redirect
            redirect = s.cycle
            tag = int(cpu.early_mispredict_tag.value)
        state = int(unit.ov_state_q.value)
        if redirect and s.cycle == redirect + 1:
            assert unit.i_flush_en.value and int(unit.i_flush_tag.value) == tag
            assert not unit.i_flush_spec.value
            if state != OV_IDLE:
                op = owners[int(unit.ov_tag_q.value)]
                assert op in (move, pop, older)
                if op == older:
                    assert not unit.ov_partial_killed.value
                    hits["older"] += 1
                else:
                    assert int(unit.ov_partial_killed.value) == 1, (
                        f"ov_partial_killed low in {OV_NAMES[state]} at gap {gap}, shift {shift}"
                    )
                    killed = state
                    hits[OV_NAMES[state]] += 1
                    if state == OV_CHK and producer == 8 and unit.ov_hazard.value:
                        hits["hazard"] += 1
        if killed and s.cycle >= redirect + 2:
            # No vector reader follows the exit. A queued younger tag
            # must not reappear after the active one is cancelled.
            assert state == OV_IDLE and not unit.ov_done.value

    s.before_edge = observe
    await _check_report(s, 42, 0x320, 0x321)
    assert retired == 4


@cocotb.test()
async def partial_branch_flush_every_ov_state_q(dut: Any) -> None:
    """Count actual younger cancellations on the trained branch's exit."""
    hits: Counter[str] = Counter()
    # Sweep the dividend shift with divisor 3 to vary the exit latency.
    # Place vadd.vv after the divide to hold either the younger v8 reader
    # or the older v4 reader in CHK.
    for shift, producer, move_first in [
        (6, 0, False),
        (8, 0, False),
        (6, 0, True),
        (8, 0, True),
        (12, 8, False),
        (12, 4, False),
    ]:
        for gap in range(11):
            await _branch_trial(dut, gap, shift, producer, move_first, hits)
    dut._log.info(
        "ov_partial_killed %s, preserved older=%d, killed on hazard=%d",
        {name: hits[name] for name in OV_NAMES.values()},
        hits["older"],
        hits["hazard"],
    )
    for state in (OV_CHK, OV_RD0, OV_CAP_MV, OV_ST1, OV_ST2, OV_REDUCE, OV_OUT):
        assert hits[OV_NAMES[state]] > 0, (OV_NAMES[state], hits)
    assert hits["older"] and hits["hazard"]


S_IDLE, S_ORDER = 0, 1


async def _assist_trial(dut: Any, mode: str) -> None:
    s = System(dut)
    s.always_ready = True
    # The coherent write gets its reply from the home. A partial sector
    # needs the other bytes from DDR, so delay the cold fill as well as B.
    s.read_latency[DATA] = 180
    s.write_latency = 120
    vector_word = 0x1122334455667788
    payload = 0x1020304050607080
    vector_data = vector_word.to_bytes(8, "little") * 3
    image = bytearray(vector_data + bytes(8))
    expected_load = int.from_bytes(image[3:11], "little")
    image[5:13] = payload.to_bytes(8, "little")
    pair = [load(22, 11, 3, 3), store(23, 11, 5, 3)]
    masks = [0, 0xFF << 5]
    if mode == "store_irq":
        pair.reverse()
        masks.reverse()
        expected_load = int.from_bytes(image[3:11], "little")
    setup = [
        enc_lui(1, s.device_base >> 12),
        *write_csr(0x305, MTVEC),
        *write_csr(0x304, 1 << 7),
        *write_csr(0x300, VS_DIRTY | 8),
        *literal(10, DATA),
        addi(11, 10, 0),
        *literal(23, payload),
        *literal(2, vector_word),
        0xC181F057,  # vsetivli zero,3,e64,m1,tu,mu
        enc_vmv_vx(8, 2),
        addi(9, 0, 3),
        enc_vse32(8) | (1 << 12),  # vse64.v v8,(x10)
    ]
    vector_pc = s.boot + 4 * (len(setup) - 1)
    branch_pc = vector_pc + 8
    if mode == "branch":
        # The cold forward branch is taken. Both skipped accesses must
        # enter the ROB and neither can start an assist.
        setup += [enc_r(1, 9, 2, 4, 12), enc_b(0, 12, 1, 12), *pair]
    first = s.boot + 4 * len(setup)
    s.program([*setup, *pair, *_report(22)])
    s.program([enc_mret()], MTVEC)
    await s.reset()
    await s.start_with_memory()
    cpu = dut.hart.cpu_inst
    unit = cpu.gen_vector_unit.u_vec_unit
    engine = cpu.gen_misaligned.engine
    done = engine.i_older_vector_mem_done
    starts: list[int] = []
    finishes: list[int] = []
    requests: list[int] = []
    interrupts: list[int] = []
    returns: list[int] = []
    wrong: list[int] = []
    commits = issue = reply = redirect = partial = 0
    waits = flushes = release = 0

    def observe() -> None:
        nonlocal waits, flushes, redirect, partial, commits, issue, reply
        cycle = s.cycle
        state = int(engine.state_q.value)
        commits += s.committed_pcs().count(vector_pc)
        if unit.o_lc_req_valid.value and unit.i_lc_req_ready.value:
            assert not issue and unit.o_lc_req_write.value
            assert int(unit.o_lc_req_addr.value) == DATA
            assert int(unit.o_lc_req_mask.value) == 0xFFFFFF
            data = int(unit.o_lc_req_data.value).to_bytes(32, "little")
            assert data[:24] == vector_data
            issue = cycle
        if unit.i_lc_resp_valid.value:
            assert issue and not reply and not unit.i_lc_resp_error.value
            reply = cycle
        if issue and not reply:
            assert not done.value and state == S_IDLE
        if mode == "branch":
            for en, req in (
                (unit.i_alloc, cpu.rob_alloc_req),
                (unit.i_alloc_2, cpu.rob_alloc_req_2),
            ):
                if en.value:
                    pc = unpack_rob_alloc_req(int(req.value))["pc"]
                    if pc in (branch_pc + 4, branch_pc + 8):
                        wrong.append(pc)
            if (
                cpu.early_mispredict_active.value
                and int(cpu.early_mispredict_pc.value) == branch_pc
            ):
                assert int(cpu.early_mispredict_redirect_pc.value) == first
                redirect = cycle
            if redirect and cycle == redirect + 1:
                assert unit.i_flush_en.value and state == S_IDLE and not done.value
                partial = cycle
        if engine.i_start.value:
            assert cpu.trap_taken.value and state == S_IDLE and done.value
            starts.append(int(cpu.rob_trap_pc.value))
        if release and cycle <= release:
            assert state == S_ORDER and not done.value, (mode, cycle, state)
            assert not cpu.trap_taken.value and not engine.o_lc_req_valid.value
            assert cpu.vec_vmem_quiet.value and cpu.ma_shield.value
            if cycle == release and mode != "branch":
                assert cpu.trap_unit_inst.m_int_pending.value
            waits += 1
            if cpu.flush_all.value and cpu.trap_taken_reg.value:
                flushes += 1
        if engine.o_lc_req_valid.value and engine.i_lc_req_ready.value:
            assert int(engine.o_lc_req_addr.value) == DATA
            requests.append(int(engine.o_lc_req_mask.value))
        if engine.o_done.value:
            finishes.append(cycle)
        if cpu.trap_taken.value and not engine.i_start.value:
            assert cpu.trap_unit_inst.o_trap_save_m.value and state == S_IDLE
            assert int(cpu.trap_cause_internal.value) == IRQ | 7
            assert int(cpu.trap_pc_internal.value) == (
                first if mode == "early" else first + 4
            )
            interrupts.append(cycle)
        if cpu.mret_taken.value:
            returns.append(cycle)

    s.before_edge = observe
    if mode == "branch":
        # Predecode can still steer from either direction predictor when
        # the BTB is disabled. Both tables can start with random contents.
        dut.i_disable_branch_prediction.value = 1
        cpu.if_stage_inst.dir_taken_f0.value = Force(0)
        cpu.if_stage_inst.f1_tage_cov.value = Force(0)
    try:
        for _ in range(1500):
            await s.step()
            if mode == "early":
                if issue and s.cycle == issue + 5:
                    assert not done.value
                    dut.i_interrupts.value = 2  # MTIP before the load assist
            elif len(starts) == 1 and not release:
                # The trap gate requires vector quiet even for the assist
                # itself. Delay the engine's copy of the acknowledgement
                # across the registered assist flush. Leave the VMT live.
                assert int(engine.state_q.value) == S_ORDER
                done.value = Force(0)
                release = s.cycle + 12
                if mode != "branch":
                    dut.i_interrupts.value = 2
            if s.cycle == release:
                done.value = Release()
            if interrupts:
                dut.i_interrupts.value = 0
            if s.effects:
                break
    finally:
        if mode == "branch":
            dut.i_disable_branch_prediction.value = 0
            cpu.if_stage_inst.dir_taken_f0.value = Release()
            cpu.if_stage_inst.f1_tage_cov.value = Release()
        done.value = Release()
        dut.i_interrupts.value = 0
    s.before_edge = None
    dut._log.info(
        "%s vector=%d..%d S_ORDER stalls=%d assist flushes=%d branch flush=%d IRQ=%s mret=%s",
        mode,
        issue,
        reply,
        waits,
        flushes,
        partial,
        interrupts,
        returns,
    )
    assert commits == 1 and reply - issue >= 180
    assert starts == [first, first + 4] and len(finishes) == 2, (starts, finishes)
    assert requests == masks
    assert int(engine.state_q.value) == S_IDLE
    assert [(a, v) for _, a, v in s.effects] == [(s.device_base, expected_load)]
    assert await s.dma(DATA) == int.from_bytes(image, "little")
    if mode != "early":
        assert waits == 12 and flushes == 1
    if mode == "branch":
        assert issue < partial < reply
        assert wrong == [branch_pc + 4, branch_pc + 8], wrong
        assert not interrupts and not returns
    else:
        assert len(interrupts) == len(returns) == 1
        assert int(cpu.csr_file_inst.mcause.value) == IRQ | 7
        assert int(cpu.csr_file_inst.mepc.value) == (
            first if mode == "early" else first + 4
        )
        if mode == "early":
            assert reply < interrupts[0] < returns[0] < finishes[0]
        else:
            assert finishes[0] < interrupts[0] < returns[0] < finishes[1]


@cocotb.test()
async def ma_engine_s_order_stall_under_irq_and_flush(dut: Any) -> None:
    """Order one vector write, a misaligned load and a misaligned store."""
    for mode in ("early", "load_irq", "store_irq", "branch"):
        await _assist_trial(dut, mode)
