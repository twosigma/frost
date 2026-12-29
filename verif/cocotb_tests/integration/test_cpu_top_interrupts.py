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

"""Interrupt entry at instruction boundaries on the standalone hart."""

from typing import Any

import cocotb

from cocotb_tests.integration.test_cpu_top import (
    DATA,
    M_SEED,
    MTVEC,
    S_SEED,
    STVEC,
    TrapBench,
    addi,
    csr,
    load,
    store,
    write_csr,
)
from cocotb_tests.integration.test_cpu_top_writethrough import atomic

IRQ = 1 << 63
MRET = 0x30200073
SRET = 0x10200073
USER = 0x1802
WFI = 0x10500073
FENCE_I = 0x0000100F
B = DATA + 64


@cocotb.test()
async def withdrawn_timer_at_csr_start(dut: Any) -> None:
    """Hold retirement on the first CSRRW acknowledgement and follow the retry through MRET."""
    b = TrapBench(dut)
    r, cpu = b.rob, b.cpu
    target = 0x1200
    b.setup += [
        *write_csr(0x340, 17),
        *write_csr(0x341, target),
        *write_csr(0x304, 128),  # MTIE
        *write_csr(0x300, 0x1808),  # MPP=M, MIE
    ]
    b.program([addi(9, 8, 1), 0x6F], target)
    pc = await b.start([csr(8, 5, 0x340), MRET])
    await b.wait_for(
        lambda: bool(r.o_csr_start.value) and int(r.head_pc.value) == pc,
        "mscratch swap",
    )
    tag = int(r.head_idx.value)
    dut._log.info("c%d CSRRW start pc=%#x tag=%d", b.cycle + 1, pc, tag)
    assert not b.file.i_csr_read_enable.value and not b.file.i_csr_write_enable.value
    # A single MTIP sample holds retirement on the next edge. The source
    # disappears before the interrupt can take, leaving the same head live.
    dut.i_interrupts.value = 2
    await b.step()
    dut.i_interrupts.value = 0
    assert r.i_csr_done.value and r.i_commit_hold.value
    assert not cpu.rob_commit_valid_raw.value
    assert not b.file.i_csr_read_enable.value and not b.file.i_csr_write_enable.value
    await b.step()
    assert r.o_csr_start.value and int(r.head_idx.value) == tag
    assert not b.file.i_csr_read_enable.value and not b.file.i_csr_write_enable.value
    assert int(r.head_pc.value) == pc and int(b.file.mscratch.value) == 17
    await b.step()
    assert r.i_csr_done.value and cpu.rob_commit_valid_raw.value
    assert not b.file.i_csr_read_enable.value and not b.file.i_csr_write_enable.value
    await b.step()
    assert b.committed_pcs() == [pc] and cpu.csr_commit_fire.value
    assert b.file.i_csr_read_enable.value and b.file.i_csr_write_enable.value
    assert int(b.file.i_csr_address.value) == 0x340
    dut._log.info("c%d mscratch access after retry", b.cycle + 1)

    returns = 0
    taken = False
    for _ in range(256):
        await b.step()
        assert (
            not b.file.i_csr_read_enable.value and not b.file.i_csr_write_enable.value
        )
        assert bool(r.i_mret_done.value) == taken
        if taken:
            assert r.i_flush_all.value and not r.o_mret_start.value
            assert not cpu.rob_commit_valid_raw.value
            dut._log.info("c%d MRET acknowledgement and flush", b.cycle + 1)
        taken = bool(b.trap.o_mret_taken.value)
        if taken:
            assert int(r.head_pc.value) == pc + 4
            returns += 1
        if target in b.committed_pcs():
            break
    else:
        raise AssertionError("return target did not retire")
    await b.step()
    assert returns == 1
    assert (b.reg(8), b.reg(9), int(b.file.mscratch.value)) == (17, 18, 99)


async def wake_with_successor(dut: Any, successor: int) -> None:
    """Wake a stalled WFI with the next instruction already in the ROB."""
    b = TrapBench(dut)
    b.setup += write_csr(0x304, 128) + write_csr(0x300, 8)
    pc = await b.start([WFI, successor, FENCE_I, 0x6F])
    r = b.rob
    await b.wait_for(
        lambda: int(r.serial_state.value) == 4 and bool(r.head_next_valid.value),
        "SERIAL_WFI_WAIT with a queued successor",
    )
    assert r.head_valid.value and b.cpu.rob_head_is_wfi.value
    assert int(r.head_pc.value) == pc and int(r.head_next_pc.value) == pc + 4
    assert not b.cpu.interrupt_pending.value and not b.cpu.rob_commit_valid_raw.value
    assert int(b.cpu.csr_priv.value) == 3 and b.cpu.csr_mstatus_mie_direct.value
    assert int(b.cpu.csr_mie.value) == 128 and b.cpu.sq_committed_empty_for_trap.value
    assert not b.cpu.u_tomasulo.lq_reservation_valid.value
    assert (b.reg(10), b.reg(5), b.reg(6)) == (DATA, 99, 1)
    b.arm()
    dut.i_interrupts.value = 2  # Hold MTIP through entry.
    await b.step()
    assert b.retired == [pc], "WFI did not commit on wake"
    assert r.head_valid.value and int(r.head_pc.value) == pc + 4
    saved = await b.wait_for_save()
    data = await b.handler_data()
    assert saved == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert b.retired == [pc] and data == (99, 41)
    assert all(addr != DATA for _, addr, _ in b.effects)


@cocotb.test()
async def wfi_wake_before_sc(dut: Any) -> None:
    """Take MTIP before a queued SC.D without a reservation."""
    await wake_with_successor(dut, atomic(3, 5, 10, 6))


@cocotb.test()
async def wfi_wake_before_amoadd(dut: Any) -> None:
    """Take MTIP before a queued AMOADD.D changes memory."""
    await wake_with_successor(dut, atomic(0, 5, 10, 6))


@cocotb.test()
async def wfi_wake_before_addi(dut: Any) -> None:
    """Take MTIP before a queued ADDI writes its destination."""
    await wake_with_successor(dut, addi(5, 5, 1))


async def enable_ssi(dut: Any, warm: bool = False, amo: bool = False) -> None:
    """Enable SSIE in S mode just before a queued atomic."""
    b = TrapBench(dut)
    start = 0x1218 if warm else 0x1200
    pc = start + (4 if amo else 8)
    b.program([17, 0], B)
    b.setup += [
        addi(11, 10, 64),
        addi(6, 0, 1 if amo else 42),
        addi(7, 0, 55),
        *write_csr(0x303, 2),
        *write_csr(0x344, 2),
        *write_csr(0x341, start),
        *write_csr(0x300, 0x802),  # MPP=S, SIE=1
    ]
    # For the drained control, warm both lines and put the CSR in the
    # next fetch block. Return that block 64 clocks after its request.
    if warm:
        b.setup += [load(8, 10, 0, 3), load(9, 11, 0, 3), 0x0FF0000F]
        b.read_latency[pc] = 64
    b.program(
        [
            *([] if amo else [atomic(2, 28, 10)]),
            store(0, 11, 0, 3),
            csr(7, 2, 0x104, 6),
            atomic(0 if amo else 3, 5, 10, 6),
            FENCE_I,
            0x6F,
        ],
        start,
    )
    b.program(
        [
            load(8, 10, 0, 3),
            load(9, 11, 0, 3),
            store(5, 1, 16, 3),
            store(8, 1, 24, 3),
            0x6F,
        ],
        STVEC,
    )
    await b.start([MRET])
    r, cpu, t = b.rob, b.cpu, b.trap
    await b.wait_for(
        lambda: bool(r.head_valid.value) and int(r.head_pc.value) == pc, "sie at head"
    )
    assert int(cpu.csr_priv.value) == 1 and cpu.csr_sstatus_sie_direct.value
    assert int(cpu.csr_mideleg_s.value) == int(cpu.csr_s_pending.value) == 1
    assert int(cpu.csr_mie.value) == int(b.file.satp.value) == 0
    assert (b.reg(5), b.reg(6), b.reg(7)) == (99, 1 if amo else 42, 55)
    assert (b.reg(10), b.reg(11)) == (DATA, B)
    b.arm(m=(*M_SEED[:2], start))
    for _ in range(64):
        if cpu.csr_commit_fire.value:
            break
        await b.step()
    else:
        raise AssertionError("no write to sie at the CSR head")
    assert b.retired == [pc] and int(b.file.i_csr_address.value) == 0x104
    assert bool(cpu.u_tomasulo.lq_reservation_valid.value) == (not amo)
    if not amo:
        assert b.reg(28) == 41
    w = b.cycle + 1
    await b.step()  # W
    await b.step()
    dispatch = cpu.u_dispatch
    assert dispatch.i_valid.value and int(dispatch.i_rs1_addr.value) == 10
    assert int(dispatch.i_rs2_addr.value) == 6
    allocated = bool(r.alloc_en.value)
    held = bool(dispatch.i_hold.value)
    assert allocated != held, "queued atomic must allocate or see dispatch hold at W+2"
    await b.step()
    assert t.s_take_armed_q.value and int(cpu.csr_mie.value) == 2
    if allocated:
        assert r.head_valid.value and int(r.head_pc.value) == pc + 4
        assert r.head_is_amo.value if amo else r.head_is_sc.value
    else:
        assert not r.head_valid.value and dispatch.i_hold.value
    # B is the only older store. On the cold path the miss reaches AXI
    # after W+3, so normal service from W+4 already provides the delay.
    assert bool(cpu.sq_committed_empty_for_trap.value) == warm
    assert any(a == B for _, _, a, *_ in b.transactions) == warm
    dut._log.info(
        "W=%d atomic alloc=%d dispatch hold=%d drained=%d", w, allocated, held, warm
    )
    await b.step()  # W+3
    saved = await b.wait_for_save(w + 1024 - b.trigger)
    assert sum(a == B for _, _, a, *_ in b.transactions) == 1
    assert cpu.sq_committed_empty_for_trap.value
    data = await b.handler_data()
    dut._log.info("t2=%d B=%d", b.reg(7), b.reg(9))
    assert (b.reg(7), b.reg(9)) == (0, 0)
    assert saved == ("s", (IRQ | 1, 0, pc + 4), STVEC)
    assert data == (99, 41) and b.retired == [pc]


@cocotb.test()
async def sie_enable_before_sc(dut: Any) -> None:
    """Take SSI before SC.D with an older cold store."""
    await enable_ssi(dut)


@cocotb.test()
async def sie_enable_before_sc_drained(dut: Any) -> None:
    """Take SSI before SC.D after the store drains."""
    await enable_ssi(dut, warm=True)


@cocotb.test()
async def sie_enable_before_amoadd(dut: Any) -> None:
    """Take SSI before AMOADD.D with an older cold store."""
    await enable_ssi(dut, amo=True)


def timer_setup(compare: int) -> list[int]:
    """Select the registered Sstc comparison as the source of STIP."""
    return [
        *write_csr(0x14D, compare),
        addi(28, 0, 1),
        (63 << 20) | (28 << 15) | (1 << 12) | (28 << 7) | 0x13,  # slli t3,t3,63
        csr(0, 28, 0x30A),
    ]


async def check_sei_and_sti(dut: Any, *, sret: bool, retained: bool) -> None:
    """Deliver both interrupts when the timer crosses its threshold at SRET or SIE set."""
    b = TrapBench(dut)
    clear = 0x1200
    pc = clear + 16
    resume = USER if sret else pc + 4
    m_vector, s_vector = MTVEC + 4 * 5, STVEC + 4 * 9
    # If M enters first, mask only STIE and return to let SEI through.
    # If S enters first, stay at its vector until STI preempts S.
    b.program([addi(28, 0, 32), csr(0, 28, 0x304, 3), MRET], m_vector)
    b.program([0x6F], s_vector)
    b.setup += [
        *write_csr(0x305, MTVEC | 1),
        *write_csr(0x105, STVEC | 1),
        *write_csr(0x303, 0x200),
        *write_csr(0x304, 0x220),
        *timer_setup(100),
        *write_csr(0x141, USER),
        *write_csr(0x341, clear),
        *write_csr(0x300, 0x802),
    ]
    b.program(
        [
            csr(0, 2, 0x100, 7),
            *[addi(8, 0, i) for i in range(3)],
            SRET if sret else csr(0, 2, 0x100, 6),
            addi(5, 0, 1),
            0x6F,
        ],
        clear,
    )
    b.program([addi(5, 0, 1), 0x6F], USER)
    b.read_latency[USER & ~31] = 16
    await b.start([MRET])
    r, t, cpu = b.rob, b.trap, b.cpu
    # The IMSIC registers i_seip. Supply the level one edge before raw
    # retirement of the sstatus clear, at the CSR completion handshake.
    await b.wait_for(
        lambda: (
            int(r.head_pc.value) == clear
            and bool(r.head_valid.value)
            and bool(r.i_csr_done.value)
        ),
        "sstatus clear completion",
    )
    assert int(cpu.csr_priv.value) == 1 and cpu.csr_sstatus_sie_direct.value
    assert not (int(cpu.csr_mstatus.value) & ((1 << 22) | (1 << 8)))
    assert int(cpu.csr_mideleg_s.value) == 4 and int(cpu.csr_mie.value) == 0x220
    assert b.file.menvcfg_stce.value and int(b.file.stimecmp.value) == 100
    assert not b.file.seip_eff.value and not b.file.stip_eff.value
    dut.i_seip.value = int(retained)
    await b.step()
    assert cpu.rob_commit_valid_raw.value and int(r.head_pc.value) == clear
    assert bool(b.file.seip_eff.value) == retained
    b.arm((*M_SEED[:2], clear), (*S_SEED[:2], USER))
    await b.step()
    assert cpu.csr_commit_fire.value and int(b.file.i_csr_address.value) == 0x100
    await b.step()
    assert not cpu.csr_sstatus_sie_direct.value and cpu.flush_all.value
    dut.i_seip.value = 1
    if sret:
        await b.wait_for(lambda: bool(t.o_sret_taken.value), "SRET take")
        assert int(t.o_trap_target.value) == USER
    else:
        await b.step()
        await b.wait_for(lambda: bool(cpu.csr_commit_fire.value), "sstatus set")
        assert int(b.file.i_csr_address.value) == 0x100
    expected_retired = list(range(clear, pc if sret else pc + 4, 4))
    assert b.retired == expected_retired
    assert not cpu.csr_sstatus_sie_direct.value and b.file.seip_eff.value
    assert not b.file.stip_eff.value and not t.m_int_pending.value
    assert bool(t.s_int_pending.value) == retained
    if retained:
        assert int(t.s_int_cause.value) == IRQ | 9
    assert not t.m_take_armed_q.value and not t.s_take_armed_q.value
    assert cpu.sq_committed_empty_for_trap.value and not cpu.trap_amo_shield.value
    assert not t.i_device_read_at_head.value
    edge = b.cycle + 1
    dut._log.info("timer edge c%d retained=%d sret=%d", edge, retained, sret)
    dut.i_mtime.value = 100
    await b.step()
    assert int(cpu.csr_s_pending.value) == 6 and b.file.stip_eff.value
    assert int(cpu.csr_priv.value) == (0 if sret else 1)
    if not sret:
        assert cpu.csr_sstatus_sie_direct.value

    # SEIP was pending before the transition. The new STIP can be sampled
    # on either side of that evaluation. Both entries share one watchdog.
    limit = edge + 256 - b.trigger
    first = await b.wait_for_save(limit)
    assert b.retired == expected_retired and int(cpu.csr_s_pending.value) == 6
    previous = 0 if sret else 1
    sei = ("s", (IRQ | 9, 0, resume), s_vector)
    if first[0] == "m":
        assert first == ("m", (IRQ | 5, 0, resume), m_vector)
        assert (int(cpu.csr_mstatus.value) >> 11) & 3 == previous
        b.rearm()
        assert await b.wait_for_save(limit) == sei
        assert int(cpu.csr_mie.value) == 0x200
        assert b.retired == [m_vector, m_vector + 4]
    else:
        assert first == sei
        assert (int(cpu.csr_mstatus.value) >> 8) & 1 == previous
        assert not cpu.csr_sstatus_sie_direct.value
        b.rearm()
        assert await b.wait_for_save(limit) == ("m", (IRQ | 5, 0, s_vector), m_vector)
        assert (int(cpu.csr_mstatus.value) >> 11) & 3 == 1
        assert all(addr == s_vector for addr in b.retired)
    # SPP records the interrupted context even if STI then preempts S.
    assert (int(cpu.csr_mstatus.value) >> 8) & 1 == previous
    assert b.reg(5) == 99 and int(cpu.csr_s_pending.value) == 6


@cocotb.test()
async def retained_sei_vs_sti_on_sret(dut: Any) -> None:
    """Deliver retained SEI and newly pending STI on return to U."""
    await check_sei_and_sti(dut, sret=True, retained=True)


@cocotb.test()
async def fresh_sei_vs_sti_on_sret(dut: Any) -> None:
    """Check both entries on SRET with no retained S request."""
    await check_sei_and_sti(dut, sret=True, retained=False)


@cocotb.test()
async def retained_sei_vs_sti_on_sie_set(dut: Any) -> None:
    """Deliver retained SEI and newly pending STI on enabling SIE."""
    await check_sei_and_sti(dut, sret=False, retained=True)


@cocotb.test()
async def fresh_sei_vs_sti_on_sie_set(dut: Any) -> None:
    """Check both entries on enabling SIE with no retained S request."""
    await check_sei_and_sti(dut, sret=False, retained=False)


async def enable_msi(b: TrapBench, successor: int) -> tuple[int, bool]:
    """Write mie.MSIE with MSIP high and a ready successor in the decoded queue."""
    b.setup += write_csr(0x300, 8) + [addi(8, 0, i) for i in range(4)]
    pc = await b.start([csr(0, 8, 0x304, 6), successor, FENCE_I, 0x6F])
    b.dut.i_interrupts.value = 1
    r, cpu, t = b.rob, b.cpu, b.trap
    await b.wait_for(
        lambda: bool(r.head_valid.value) and int(r.head_pc.value) == pc, "mie at head"
    )
    assert int(cpu.csr_priv.value) == 3 and cpu.csr_mstatus_mie_direct.value
    assert int(cpu.csr_mie.value) == 0 and int(b.file.mip.value) == 8
    assert cpu.sq_committed_empty_for_trap.value and not cpu.flush_all.value
    assert not b.file.mcountinhibit_ir.value
    b.arm()
    await b.wait_for(lambda: bool(cpu.csr_commit_fire.value), "MSIE write")
    assert b.retired == [pc] and int(b.file.i_csr_address.value) == 0x304
    assert cpu.decoded_queue_valid.value and int(cpu.dbg_id_pc.value) == pc + 4
    assert int(cpu.dbg_id_instr.value) == successor
    assert not t.m_int_pending.value
    w = b.cycle + 1
    await b.step()
    assert cpu.csr_irq_update_q.value and int(cpu.csr_mie.value) == 8
    assert t.m_int_pending_comb.value and cpu.u_dispatch.i_valid.value
    allocated = bool(r.alloc_en.value)
    assert allocated != bool(cpu.u_dispatch.i_hold.value)
    await b.step()
    assert t.m_int_pending.value and r.i_commit_hold.value
    assert bool(r.head_valid.value) == allocated
    if allocated:
        assert int(r.head_pc.value) == pc + 4
    b.dut._log.info(
        "W=%d queued=%#x alloc=%d wfi_seed=%d instret=%d",
        w,
        pc + 4,
        allocated,
        int(cpu.wfi_resume_seed.value),
        int(b.file.instret_counter.value),
    )
    return pc, allocated


async def check_msi_count(dut: Any, successor: int) -> None:
    """Measure minstret at the same MSI boundary with WFI or ADDI queued."""
    b = TrapBench(dut)
    # Read minstret in the first handler instruction, after the count pipeline drains.
    b.program([csr(8, 0, 0xB02, 2), store(8, 1, 16, 3), 0x6F], MTVEC)
    pc, allocated = await enable_msi(b, successor)
    if allocated and successor == WFI:
        assert b.cpu.rob_head_is_wfi.value and int(b.cpu.rob_trap_cause.value) == 0
        assert int(b.rob.serial_state.value) == 0
    saved = await b.wait_for_save()
    assert b.retired == [pc] and b.reg(5) == 99
    count = await b.until_write(b.device_base + 16, 1024)
    expected = len(b.setup) + 1
    dut._log.info("handler minstret=%d expected=%d", count, expected)
    assert saved == ("m", (IRQ | 3, 0, pc + 4), MTVEC)
    assert count == expected


@cocotb.test()
async def mie_enable_before_wfi(dut: Any) -> None:
    """Check the return PC and minstret when MSIE is enabled before WFI."""
    await check_msi_count(dut, WFI)


@cocotb.test()
async def mie_enable_before_addi_counts_only_csr(dut: Any) -> None:
    """Substitute ADDI for WFI and check the same PC and retirement count."""
    await check_msi_count(dut, addi(5, 5, 1))


async def check_msi_with_misaligned_base(dut: Any, *, lr: bool) -> None:
    """Use the same unaligned a0 and destination for LR.D and its ADDI control."""
    b = TrapBench(dut)
    b.setup += [addi(10, 10, 1), addi(6, 0, 99)]
    pc, allocated = await enable_msi(b, atomic(2, 6, 10) if lr else addi(6, 10, 0))
    assert b.reg(10) == DATA + 1 and b.reg(6) == 99
    if allocated and lr:
        assert b.rob.head_is_lr.value and b.cpu.rob_head_is_amo.value
    saved = await b.wait_for_save()
    assert b.retired == [pc] and b.reg(6) == 99
    assert all(addr < DATA for _, _, addr, *_ in b.transactions)
    assert saved == ("m", (IRQ | 3, 0, pc + 4), MTVEC)


@cocotb.test()
async def mie_enable_before_misaligned_lr(dut: Any) -> None:
    """Take MSI before LR.D can report a misaligned address."""
    await check_msi_with_misaligned_base(dut, lr=True)


@cocotb.test()
async def mie_enable_before_addi_with_misaligned_base(dut: Any) -> None:
    """Take MSI before ADDI can copy the unaligned address into t1."""
    await check_msi_with_misaligned_base(dut, lr=False)


async def check_mret_priority(dut: Any, *, rollover: bool) -> None:
    """Compare MRET with a withdrawing or steady STI while LCOFI stays live."""
    b = TrapBench(dut)
    b.setup += [
        *write_csr(0x300, 0),  # MPP=U, MIE=0
        *write_csr(0x341, USER),
        *write_csr(0x303, 2),  # Delegate only SSI.
        addi(28, 0, 1),
        0x03FE1E13,  # slli t3,t3,63
        csr(0, 28, 0x14D),  # stimecmp
        csr(0, 28, 0x30A),  # menvcfg.STCE
        *write_csr(0x344, 0x2002),  # LCOFIP and SSIP
        *write_csr(0x304, 0x2022),
    ]
    b.program([addi(5, 0, 1), 0x6F], USER)
    b.read_latency[USER & ~31] = 64
    await b.start([MRET])
    t, cpu, f = b.trap, b.cpu, b.file
    wrap = 1 << 64
    dut.i_mtime.value = wrap - 3
    await b.wait_for(lambda: bool(t.o_mret_taken.value), "MRET to U")
    assert int(t.o_trap_target.value) == USER and int(cpu.csr_priv.value) == 3
    assert not (int(cpu.csr_mstatus.value) & 0x1808)
    assert int(f.mideleg.value) == 2 and int(cpu.csr_mie.value) == 0x2022
    assert f.menvcfg_stce.value and int(f.stimecmp.value) == 1 << 63
    assert int(f.mip.value) == 0x2022 and cpu.sq_committed_empty_for_trap.value
    b.arm(m=(*M_SEED[:2], USER))
    await b.step()
    assert int(cpu.csr_priv.value) == 0 and t.mret_interrupt_inhibit.value
    dut.i_mtime.value = wrap - 2
    await b.step()

    # T is the first uninhibited sample. The registered Sstc comparison
    # keeps STIP high through T+1, when both requests arm.
    assert not t.mret_interrupt_inhibit.value
    assert t.m_int_pending_comb.value and t.s_int_pending_comb.value
    assert not t.m_int_pending.value and not t.s_int_pending.value
    assert int(f.mip.value) == 0x2022
    sample = b.cycle + 1
    dut.i_mtime.value = wrap - 1
    await b.step()  # T
    assert t.m_int_pending.value and t.s_int_pending.value
    assert int(t.m_int_cause.value) == IRQ | 5 and int(t.s_int_cause.value) == IRQ | 1
    assert int(f.mip.value) == 0x2022
    if rollover:
        dut.i_mtime.value = 0
    await b.step()  # T+1
    assert t.m_take_armed_q.value and t.s_take_armed_q.value
    assert int(f.mip.value) == (0x2002 if rollover else 0x2022)
    assert t.lcof_m_enabled.value and t.ssip_s_enabled.value
    assert not b.rob.head_valid.value and cpu.sq_committed_empty_for_trap.value
    dut._log.info(
        "T=%d rollover=%d mip=%#x M/S ready=%d/%d",
        sample,
        rollover,
        int(f.mip.value),
        int(t.m_int_take_ready.value),
        int(t.s_int_take_ready.value),
    )
    if rollover:
        dut.i_mtime.value = 1
    saved = await b.wait_for_save()
    assert not b.retired and b.reg(5) == 99
    # LCOFI requires M before S throughout. The specific M cause follows
    # FROST's live-source recheck after the selection and arming edges above.
    cause = 13 if rollover else 5
    assert saved == ("m", (IRQ | cause, 0, USER), MTVEC)
    assert (int(cpu.csr_mstatus.value) >> 11) & 3 == 0


@cocotb.test()
async def lcofi_before_ssi_on_timer_rollover(dut: Any) -> None:
    """Keep M priority on return to U when STIP clears and LCOFIP stays set."""
    await check_mret_priority(dut, rollover=True)


@cocotb.test()
async def sti_before_ssi_with_steady_timer(dut: Any) -> None:
    """Keep STIP high so the original M selection survives through entry."""
    await check_mret_priority(dut, rollover=False)


@cocotb.test()
async def timer_waits_for_launched_amoadd(dut: Any) -> None:
    """Deliver MTIP during a cached AMO miss and observe exactly one addition."""
    b = TrapBench(dut)
    b.setup += write_csr(0x304, 128) + write_csr(0x300, 8)
    pc = await b.start([atomic(0, 5, 10, 6), FENCE_I, 0x6F])
    await b.wait_for(
        lambda: any(op == "read" and a == DATA for _, op, a, *_ in b.transactions),
        "AMOADD.D refill",
    )
    assert (
        b.cpu.coherent_atomic_active.value and not b.cpu.coherent_atomic_retired.value
    )
    assert b.rob.head_valid.value and int(b.rob.head_pc.value) == pc
    b.arm()
    dut.i_interrupts.value = 2
    assert await b.wait_for_save() == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert b.retired == [pc] and not b.cpu.coherent_atomic_active.value
    assert await b.handler_data() == (41, 42)


@cocotb.test()
async def illegal_amo_does_not_shield_timer(dut: Any) -> None:
    """Check that an illegal OPC_AMO does not raise the AMO interrupt shield."""
    illegal_amo = 0x2800202F  # OPC_AMO with reserved funct5=5'b00101, funct3=2
    for body, offset, label in (
        ([illegal_amo, 0x6F], 0, "first"),
        ([addi(7, 0, 1), illegal_amo, 0x6F], 4, "after_addi"),
    ):
        b = TrapBench(dut)
        b.setup += write_csr(0x304, 128) + write_csr(0x300, 8)
        pc = await b.start(body)
        target_pc = pc + offset
        await b.wait_for(
            lambda: (
                bool(b.rob.head_valid.value) and int(b.rob.head_pc.value) == target_pc
            ),
            f"illegal OPC_AMO at ROB head ({label})",
        )
        head_is_amo = bool(b.rob.o_head_is_amo.value)
        b.arm()
        dut.i_interrupts.value = 2
        await b.step()
        shield = bool(b.cpu.trap_amo_shield.value)
        saved = await b.wait_for_save()
        dut.i_interrupts.value = 0
        dut._log.info(
            "illegal_amo %s: o_head_is_amo=%s trap_amo_shield=%s saved=%s",
            label,
            head_is_amo,
            shield,
            saved,
        )
        assert not head_is_amo, f"o_head_is_amo set on illegal AMO ({label})"
        assert not shield, f"trap_amo_shield raised on illegal AMO ({label})"
        assert saved == ("m", (IRQ | 7, 0, target_pc), MTVEC), (label, saved)


@cocotb.test()
async def timer_between_consecutive_amoadds(dut: Any) -> None:
    """Assert MTIP as a protected AMO retires with another already queued."""
    b = TrapBench(dut)
    b.setup += write_csr(0x304, 128) + write_csr(0x300, 8)
    amo = atomic(0, 5, 10, 6)
    pc = await b.start([amo, amo, FENCE_I, 0x6F])
    await b.wait_for(
        lambda: (
            bool(b.cpu.rob_commit_valid_raw.value) and int(b.rob.head_pc.value) == pc
        ),
        "first AMOADD.D ready to retire",
    )
    assert b.cpu.coherent_head_protected.value
    assert b.rob.head_next_valid.value and int(b.rob.head_next_pc.value) == pc + 4
    b.arm()
    dut.i_interrupts.value = 2
    assert await b.wait_for_save() == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert b.retired == [pc]
    assert await b.handler_data() == (41, 42)
