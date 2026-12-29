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

"""Check precise debug entry and timer interrupt progress at retirement."""

from typing import Any, Literal

import cocotb
from cocotb_tests.integration.test_cpu_top import (
    System,
    _jal_x0,
    addi,
    csr,
    store,
    trap_program,
)
from encoders.instruction_encode import enc_b, enc_lui


async def _check_boot_halt(
    dut: Any, trigger: Literal["reset", "release", "fetch"]
) -> None:
    """Halt before retirement and resume at the boot PC without editing DPC."""
    s = System(dut, boot=0x1000)
    cpu = dut.hart.cpu_inst
    # A self-loop at each possible target distinguishes a bad resume from a
    # fetch fault. Use the normal debug park and resume addresses.
    for pc in (0, s.boot, 0x17C00):
        s.program([_jal_x0(0)], pc)
    s.program([0x7B200073], 0x17C38)  # DRET
    await s.reset(haltreq=trigger == "reset")
    fetch_due = None
    if trigger == "fetch":
        for _ in range(100):
            assert not int(cpu.rob_commit_valid_raw.value)
            await s.step()
            if s.transactions:
                _, kind, addr, _, _, prot = s.transactions[0]
                assert kind == "read" and addr == s.boot and prot & 4
                fetch_due = s.reads[0][0]
                break
        else:
            raise AssertionError("boot fetch was not accepted")
    if trigger != "reset":
        dut.i_dbg_haltreq.value = 1
    for _ in range(100):
        assert not int(cpu.rob_commit_valid_raw.value)
        await s.step()
        if int(dut.o_dbg_parked.value):
            break
    else:
        raise AssertionError("halt did not park the hart")
    if fetch_due is not None:
        assert s.cycle < fetch_due, "boot fetch returned before the hart parked"

    dpc = int(cpu.csr_dpc.value)
    dut._log.info("Parked before retirement at cycle %d, DPC=%#x", s.cycle, dpc)
    dut.i_dbg_haltreq.value = 0
    dut.i_dbg_go_addr.value = 0x17C38
    dut.i_dbg_go.value = 1
    target = None
    for _ in range(1000):
        go_taken = int(dut.o_dbg_go_taken.value)
        if int(cpu.dret_taken.value):
            target = int(cpu.trap_target.value)
            dut._log.info("DRET at cycle %d, target=%#x", s.cycle + 1, target)
        await s.step()
        if go_taken:  # Hold GO through the acceptance edge.
            dut.i_dbg_go.value = 0
        assert not int(dut.o_dbg_cmd_err.value)
        if not int(dut.o_debug_mode.value) and int(dut.o_debug_commit_valid.value):
            pc = int(dut.o_debug_commit_pc.value)
            dut._log.info(
                "First resumed PC=%#x at cycle %d, boot=%#x", pc, s.cycle, s.boot
            )
            assert dpc == target == pc == s.boot
            return
    raise AssertionError("DRET did not resume execution")


@cocotb.test()
async def halt_before_first_retirement(dut: Any) -> None:
    """Request a halt on reset release, before the first instruction retires."""
    await _check_boot_halt(dut, "release")


@cocotb.test()
async def halt_during_reset(dut: Any) -> None:
    """Hold the halt request across reset and resume at the sampled boot PC."""
    await _check_boot_halt(dut, "reset")


@cocotb.test()
async def halt_during_boot_fetch(dut: Any) -> None:
    """Halt between acceptance of the first instruction read and its response."""
    await _check_boot_halt(dut, "fetch")


@cocotb.test()
async def lr_store_jump_timer_progress(dut: Any) -> None:
    """Check that a warm LR.D, SD and JAL loop services a held MTIP."""
    s = System(dut, boot=0x80000000)
    cpu = dut.hart.cpu_inst
    trap = cpu.trap_unit_inst
    setup = [
        # trap_program leaves a0 pointing at mtvec (boot + 0x100).
        addi(10, 10, 0x100),  # a0 = boot + 0x200
        addi(11, 10, 64),  # different cached line
        addi(12, 0, 128),  # store data independent of LR
        csr(0, 12, 0x304),  # mie.MTIE
        csr(0, 8, 0x300, 6),  # csrsi mstatus, MIE
    ]
    loop = [
        0x100532AF,  # lr.d t0, (a0)
        store(12, 11, 0, 3),  # sd a2, 0(a1)
        _jal_x0(-8),  # jal x0, -8
    ]
    lr = trap_program(s, setup + loop) + 4 * len(setup)
    await s.reset()
    warm = 0
    for _ in range(5000):
        await s.step()
        assert not int(cpu.trap_taken.value)
        if int(cpu.head_valid.value) and int(cpu.rob_trap_pc.value) == lr:
            if warm >= 8 and int(cpu.trap_amo_shield.value):
                break
            warm += int(cpu.rob_commit_valid_raw.value)
    else:
        raise AssertionError("loop did not reach a warm shielded LR")

    dut.i_interrupts.value = 2  # MTIP
    # The protected LR may finish. The following SD and JAL must not
    # retire under its shield, even together on the very next cycle.
    armed_at = retired_at = None
    for _ in range(5000):
        await s.step()
        if not int(trap.m_take_armed_q.value):
            assert armed_at is None, "MTIP disarmed without a take"
            continue
        assert int(trap.m_int_eligible.value)
        if armed_at is None:
            armed_at = s.cycle
        if int(cpu.trap_taken.value):
            assert not int(cpu.rob_commit_valid_raw.value)
            assert retired_at is not None and s.cycle == retired_at + 1
            dut._log.info(
                "MTIP armed at %d, LR retired at %d, MTIP taken at %d",
                armed_at + 1,
                retired_at + 1,
                s.cycle + 1,
            )
            assert await s.until_write(0x40000010) == (1 << 63) | 7  # mcause
            assert await s.until_write(0x40000018) == lr + 4  # mepc points at SD
            return
        assert retired_at is None, "MTIP missed the boundary after LR"
        assert int(cpu.trap_amo_shield.value)
        if int(cpu.rob_commit_valid_raw.value):
            assert int(cpu.rob_trap_pc.value) == lr
            assert not int(cpu.rob_commit_2_valid_raw.value)
            assert int(cpu.sq_committed_empty_for_trap.value)
            retired_at = s.cycle
    raise AssertionError(f"MTIP timed out: {armed_at=} {retired_at=}")


async def _check_timer_before_wfi(dut: Any, op: Literal["SC.D", "AMOADD.D"]) -> None:
    """Observe one protected write and a precise interrupt in each memory region."""
    for boot in (0x80000000, 0x1000):
        s = System(dut, boot=boot)
        cpu = dut.hart.cpu_inst
        setup = [
            addi(10, 10, 0x100),  # a0 = boot + 0x200
            addi(12, 0, 128),
            csr(0, 12, 0x304),  # mie.MTIE
            csr(0, 8, 0x300, 6),  # csrsi mstatus, MIE
        ]
        if op == "SC.D":
            setup.append(0x100532AF)  # lr.d t0, (a0)
            atomic = 0x18C5332F  # sc.d t1, a2, (a0)
            expected = 128
        else:
            atomic = 0x00C5332F  # amoadd.d t1, a2, (a0)
            s.memory[boot + 0x200] = 7
            expected = 7 + 128
        pc = trap_program(s, setup + [atomic, 0x10500073]) + 4 * len(setup)
        await s.reset()
        for _ in range(5000):
            await s.step()
            if (
                int(cpu.head_valid.value)
                and int(cpu.rob_trap_pc.value) == pc
                and int(cpu.amo_at_head_shield_q.value)
            ):
                break
        else:
            raise AssertionError(f"{op} did not reach the protected head")

        dut.i_interrupts.value = 2
        retired = writes = 0
        for _ in range(5000):
            await s.step()
            if op == "SC.D":
                writes += int(dut.hart.coherent_sc_write_done.value)
            elif int(cpu.amo_mem_write_done.value):
                writes += 1
                assert int(cpu.amo_mem_write_data.value) == expected
            if int(cpu.rob_commit_valid_raw.value):
                assert int(cpu.rob_trap_pc.value) == pc
                assert not int(cpu.rob_commit_2_valid_raw.value)
                retired += 1
            if int(cpu.trap_taken.value):
                assert not int(cpu.rob_commit_valid_raw.value)
                break
        else:
            raise AssertionError(f"pending MTIP did not follow {op}")
        assert retired == 1
        if boot == 0x1000:
            assert [v for _, addr, v in s.effects if addr == boot + 0x200] == [expected]
        if boot == 0x80000000 or op == "AMOADD.D":
            assert writes == 1
        assert await s.until_write(0x40000010) == (1 << 63) | 7
        assert await s.until_write(0x40000018) == pc + 4


@cocotb.test()
async def timer_during_sc_before_wfi(dut: Any) -> None:
    """Allow one successful SC, then take MTIP before the following WFI."""
    await _check_timer_before_wfi(dut, "SC.D")


@cocotb.test()
async def timer_during_amoadd_before_wfi(dut: Any) -> None:
    """Complete AMOADD.D exactly once, then take MTIP at the following WFI."""
    await _check_timer_before_wfi(dut, "AMOADD.D")


def _fp_r(funct7: int, rs2: int, rs1: int, rm: int, rd: int) -> int:
    """Encode an OP-FP instruction."""
    return (funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (rm << 12) | (rd << 7) | 0x53


def _divu(rd: int, rs1: int, rs2: int) -> int:
    """Encode RV64M DIVU."""
    return (0x01 << 25) | (rs2 << 20) | (rs1 << 15) | (5 << 12) | (rd << 7) | 0x33


def _slli(rd: int, rs1: int, shamt: int) -> int:
    """Encode RV64I SLLI."""
    return ((shamt & 0x3F) << 20) | (rs1 << 15) | (1 << 12) | (rd << 7) | 0x13


def _fp_setup() -> list[int]:
    """Enable FS=Clean, clear fflags, and load scalar FP test operands."""
    # f0 = +0.0f, f1 = 1.0f, f2 = 2.0f, f3 = ~max_f32, f4 = sNaN, f5 = 3.0f,
    # f6 = 2.0d, f7 = 1.0d, f8 = 3.0d. Leave FS = Clean (2) and fflags = 0.
    return [
        enc_lui(15, 0x6),  # x15 = 0x6000 (FS=Dirty for setup)
        csr(0, 15, 0x300, 1),  # csrw mstatus, x15
        _fp_r(0x78, 0, 0, 0, 0),  # fmv.w.x f0, x0 (+0.0)
        enc_lui(16, 0x3F800),
        _fp_r(0x78, 0, 16, 0, 1),  # fmv.w.x f1, 1.0f
        enc_lui(16, 0x40000),
        _fp_r(0x78, 0, 16, 0, 2),  # fmv.w.x f2, 2.0f
        enc_lui(16, 0x7F7FF),
        _fp_r(0x78, 0, 16, 0, 3),  # fmv.w.x f3, ~max_f32
        enc_lui(16, 0x7F800),
        addi(16, 16, 1),
        _fp_r(0x78, 0, 16, 0, 4),  # fmv.w.x f4, sNaN
        enc_lui(16, 0x40400),
        _fp_r(0x78, 0, 16, 0, 5),  # fmv.w.x f5, 3.0f
        addi(16, 0, 1),
        _slli(16, 16, 62),
        _fp_r(0x79, 0, 16, 0, 6),  # fmv.d.x f6, 2.0d
        enc_lui(16, 0x3FF00),
        _slli(16, 16, 32),
        _fp_r(0x79, 0, 16, 0, 7),  # fmv.d.x f7, 1.0d
        enc_lui(16, 0x40080),
        _slli(16, 16, 32),
        _fp_r(0x79, 0, 16, 0, 8),  # fmv.d.x f8, 3.0d
        csr(0, 0, 0x001, 1),  # csrw fflags, x0 (writes FS=Dirty)
        enc_lui(15, 0x4),  # x15 = 0x4000 (FS=Clean)
        csr(0, 15, 0x300, 1),  # csrw mstatus, x15 (leaves fflags=0, FS=Clean)
        addi(21, 0, 1001),
        addi(22, 0, 7),
        0x400000B7,  # x1 = MMIO base (0x4000_0000)
    ]


@cocotb.test()
async def scalar_fp_flags_on_same_clock_recovery_and_trap(dut: Any) -> None:
    """Check retiring flags at recovery, squashed flags and flags at ECALL entry."""
    # Case 1: on cached L1I (boot=0x8000_0000), run a 1-iteration warmup pass
    # (x28=0, bne not taken) to populate L1I across the entire body, then clear
    # mstatus.FS=Clean and fflags=0 and run the measured pass (x28=1, bne
    # mispredicted taken with prediction disabled) so an out-of-order SLLI
    # chain sweeps bne's early_mispredict_active / flush_pipeline across the
    # exact registered commit-bus cycle of an iterative NX-raising FP op while
    # squashing wrong-path NV and OF|NX ops.
    fp_ops = (
        ("fdiv.d", _fp_r(0x0D, 8, 7, 0, 10)),
        ("fsqrt.d", _fp_r(0x2D, 0, 6, 0, 10)),
        ("fdiv.s", _fp_r(0x0C, 5, 1, 0, 10)),
    )
    same_clock_hits = 0
    seen_pairs: list[tuple[str, int, int, int | None, int | None]] = []
    for op_name, fp_insn in fp_ops:
        for pad in (0, 1, 2, 3):
            for chain in range(28):
                s = System(dut, boot=0x80000000)
                s.fast_axi = True
                s.always_ready = True
                cpu = dut.hart.cpu_inst
                body = [
                    *_fp_setup(),
                    addi(28, 0, 0),  # x28 = 0 (warmup pass)
                ]
                loop_idx = len(body)
                body.extend(
                    [
                        csr(0, 0, 0x001, 1),  # csrw fflags, x0
                        csr(0, 15, 0x300, 1),  # csrw mstatus, x15 (FS=Clean)
                        fp_insn,  # sets NX (0x01)
                        *[addi(0, 0, 0) for _ in range(pad)],
                        addi(20, 28, 0),  # x20 = 0 (warmup) or 1 (measured)
                        *[_slli(20, 20, 1) for _ in range(chain)],
                        enc_b(0, 20, 1, 16),  # bne x0, x20, +16
                        # Wrong-path FP ops that raise NV (0x10) and OF|NX (0x05):
                        _fp_r(0x50, 1, 4, 1, 25),  # flt.s x25, f4 (sNaN), f1 -> NV
                        _fp_r(0x08, 2, 3, 0, 12),  # fmul.s f12, f3, f2 -> OF|NX
                        addi(0, 0, 0),
                        # Recovery target (+16 from bne):
                        enc_b(0, 28, 0, 24),  # beq x0, x28, +24 (warmup loopback)
                        csr(18, 0, 0x001, 2),  # csrr x18, fflags
                        csr(19, 0, 0x300, 2),  # csrr x19, mstatus
                        store(18, 1, 0x10, 3),
                        store(19, 1, 0x18, 3),
                        0x0000006F,
                        # Warmup loopback (+24 from beq):
                        addi(28, 0, 1),
                        store(28, 1, 0x08, 3),  # mark start of measured pass
                    ]
                )
                body.append(_jal_x0((loop_idx - len(body)) * 4))
                s.program(body)
                await s.reset()
                dut.i_disable_branch_prediction.value = 1
                saw_flush = False
                hit_this = False
                fp_cycle: int | None = None
                flush_cycle: int | None = None

                def watch() -> None:
                    nonlocal same_clock_hits, saw_flush, hit_this, fp_cycle, flush_cycle
                    if not any(addr == 0x40000008 for _, addr, _ in s.effects):
                        return
                    if int(cpu.rob_commit_any_fp_flags_valid.value):
                        fp_cycle = s.cycle
                    if int(cpu.flush_pipeline.value):
                        saw_flush = True
                        if int(cpu.early_mispredict_active.value):
                            flush_cycle = s.cycle
                            if int(cpu.rob_commit_any_fp_flags_valid.value):
                                same_clock_hits += 1
                                hit_this = True

                s.before_edge = watch
                got_fflags = await s.until_write(0x40000010)
                got_mstatus = await s.until_write(0x40000018)
                assert saw_flush, (
                    f"{op_name} pad={pad} chain={chain}: expected recovery "
                    f"flush (recent={seen_pairs[-8:]})"
                )
                assert got_fflags == 0x01, (
                    f"{op_name} pad={pad} chain={chain}: fflags={got_fflags:#x} != 0x1"
                )
                assert ((got_mstatus >> 13) & 3) == 3, (
                    f"{op_name} pad={pad} chain={chain}: mstatus={got_mstatus:#x}"
                )
                seen_pairs.append((op_name, pad, chain, fp_cycle, flush_cycle))
                if hit_this:
                    dut._log.info(
                        "same-clock FP flag commit + flush_pipeline hit at "
                        "%s pad=%d chain=%d (cycle=%s)",
                        op_name,
                        pad,
                        chain,
                        fp_cycle,
                    )
                    break
            if same_clock_hits:
                break
        if same_clock_hits:
            break
    assert same_clock_hits >= 1, (
        f"sweep never retired FP flags on flush_pipeline edge: {seen_pairs[:16]}"
    )

    # Case 2: pure squashed wrong-path FP ops behind a slow branch must leave
    # fflags == 0 and mstatus.FS == Clean (2) after 40 further instructions.
    s = System(dut)
    cpu = dut.hart.cpu_inst
    body = [
        *_fp_setup(),
        _divu(20, 21, 22),  # delay the branch to allow speculative FP execution
        enc_b(0, 20, 1, 20),  # bne x20, x0, +20 (taken)
        _fp_r(0x50, 1, 4, 1, 25),  # wrong-path flt.s sNaN -> NV
        _fp_r(0x08, 2, 3, 0, 12),  # wrong-path fmul.s max*2 -> OF|NX
        _fp_r(0x00, 1, 1, 0, 13),  # wrong-path fadd.s 1+1 -> FP dest write
        addi(0, 0, 0),
        # Execute 40 additions after the taken branch before reading the CSRs.
        *[addi(26, 26, 1) for _ in range(40)],
        csr(18, 0, 0x001, 2),
        csr(19, 0, 0x300, 2),
        store(18, 1, 0x10, 3),
        store(19, 1, 0x18, 3),
        0x0000006F,
    ]
    s.program(body)
    await s.reset()
    saw_flush = False

    def watch_squash() -> None:
        nonlocal saw_flush
        if int(cpu.flush_en.value):
            saw_flush = True

    s.before_edge = watch_squash
    assert await s.until_write(0x40000010) == 0
    got_mstatus = await s.until_write(0x40000018)
    assert saw_flush
    assert ((got_mstatus >> 13) & 3) == 2, f"FS dirtied by squash: {got_mstatus:#x}"

    # Case 3: older FDIV.S (DZ=0x08) immediately before ECALL must be visible
    # in fflags and mstatus.FS at trap handler entry.
    s = System(dut)
    trap_prefix = (
        csr(24, 0, 0x001, 2),  # fflags at trap entry
        store(24, 1, 0x28, 3),
        csr(25, 0, 0x300, 2),  # mstatus at trap entry
        store(25, 1, 0x30, 3),
    )
    trap_program(
        s,
        [
            *_fp_setup(),
            _fp_r(0x0C, 0, 1, 0, 10),  # fdiv.s f10, f1, f0 -> DZ (0x08)
            0x00000073,  # ecall
        ],
        trap_prefix=trap_prefix,
    )
    await s.reset()
    assert await s.until_write(0x40000028) == 0x08
    got_trap_mstatus = await s.until_write(0x40000030)
    assert ((got_trap_mstatus >> 13) & 3) == 3, hex(got_trap_mstatus)
    assert await s.until_write(0x40000010) == 11  # Machine ECALL
