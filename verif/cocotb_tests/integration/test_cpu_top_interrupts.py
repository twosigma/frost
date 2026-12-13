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

from collections.abc import Callable
from typing import Any

import cocotb

from cocotb_tests.integration.test_cpu_top import System, addi, csr, load, store
from cocotb_tests.integration.test_cpu_top_writethrough import atomic

IRQ = 1 << 63
MRET = 0x30200073
SRET = 0x10200073
USER = 0x1802
WFI = 0x10500073
FENCE_I = 0x0000100F
DATA = 0x80000000
B = DATA + 64
MTVEC = 0x1400
STVEC = 0x1600
M_SEED = (5, 0x110, 0x220)
S_SEED = (6, 0x330, 0x440)
Trap = tuple[int, int, int]


def write_csr(number: int, value: int) -> list[int]:
    """Write a positive constant via x28."""
    upper = (value + 0x800) >> 12
    prefix = [(upper << 12) | (28 << 7) | 0x37] if upper else []
    return prefix + [addi(28, 28 if upper else 0, value), csr(0, 28, number)]


class TrapBench(System):
    """Drive only hart inputs and sample the ROB and trap CSRs at the save edge."""

    def __init__(self, dut: Any) -> None:
        """Keep the setup separate from the handlers and their data."""
        super().__init__(dut)
        self.cpu = dut.hart.cpu_inst
        self.rob = self.cpu.u_tomasulo.u_rob
        self.file = self.cpu.csr_file_inst
        self.trap = self.cpu.trap_unit_inst
        self.retired: list[int] = []
        self.saved: tuple[str, Trap, int] | None = None
        self.trigger = 0
        self.program([41, 0], DATA)
        self.setup = [
            0x400000B7,  # lui ra,0x40000 (MMIO)
            0x00109513,  # slli a0,ra,1 (cached DDR)
            addi(5, 0, 99),
            addi(6, 0, 1),
            *write_csr(0x305, MTVEC),
            *write_csr(0x105, STVEC),
        ]
        for base, seed in ((0x340, M_SEED), (0x140, S_SEED)):
            for offset, value in zip((2, 3, 1), seed, strict=True):
                self.setup += write_csr(base + offset, value)
        for handler in (MTVEC, STVEC):
            self.program(
                [load(8, 10, 0, 3), store(5, 1, 16, 3), store(8, 1, 24, 3), 0x6F],
                handler,
            )

    def reg(self, index: int) -> int:
        """Read the committed register through its live value table."""
        port = self.cpu.ooo_register_files_inst.regfile_inst.gen_read_port[
            0
        ].gen_multi_write.read_port_ram
        bank = int(port.lvt[index].value)
        return int(port.g_banks[bank].u_bank.ram[index].value)

    def bank(self, mode: str) -> Trap:
        """Read cause, tval and epc in that order."""
        return (
            int(getattr(self.file, mode + "cause").value),
            int(getattr(self.file, mode + "tval").value),
            int(getattr(self.file, mode + "epc").value),
        )

    async def start(self, body: list[int]) -> int:
        """Boot from reset with the first-save monitor already active."""
        self.program(self.setup + body)
        await self.reset()
        self.reset_cycle = self.cycle
        self.before_edge = self.observe
        return self.boot + 4 * len(self.setup)

    async def wait_for(self, condition: Callable[[], bool], event: str) -> None:
        """Bound setup from reset and distinguish an absent stimulus from a late trap."""
        while not condition():
            assert self.cycle - self.reset_cycle < 65535, f"setup missed {event}"
            await self.step()

    def arm(self, m: Trap = M_SEED, s: Trap = S_SEED) -> None:
        """Validate and snapshot the CSR banks before the triggering request."""
        self.snapshot = {"m": self.bank("m"), "s": self.bank("s")}
        assert self.snapshot == {"m": m, "s": s}, self.snapshot
        assert self.cycle - self.reset_cycle < 65536
        self.trigger = self.cycle + 1
        self.dut._log.info("trigger=%d banks=%s", self.trigger, self.snapshot)

    def observe(self) -> None:
        """Sample both retirement slots and the first trap before the rising edge."""
        cpu, r, t = self.cpu, self.rob, self.trap
        m, s = int(t.o_trap_save_m.value), int(t.o_trap_save_s.value)
        if self.dut.o_axi_arvalid.value and self.dut.i_axi_arready.value:
            self.dut._log.info(
                "c%d AR id=%d addr=%#x",
                self.cycle,
                int(self.dut.o_axi_arid.value),
                int(self.dut.o_axi_araddr.value),
            )
        if not self.trigger:
            assert not (m or s), (
                f"trap before stimulus at {self.cycle}: {int(t.o_trap_cause.value):#x}"
            )
            return
        commits = []
        if cpu.rob_commit_valid_raw.value:
            commits.append(int(r.head_pc.value))
        if cpu.rob_commit_2_valid_raw.value:
            commits.append(int(r.head_next_pc.value))
        self.retired.extend(commits)
        sc = cpu.u_tomasulo.sc_pending_unit_inst
        if sc.coherent_selected_q.value or sc.sc_fire_now.value:
            self.dut._log.info(
                "c%d coherent_selected=%d sc_fire=%d result_zero=%d",
                self.cycle,
                int(sc.coherent_selected_q.value),
                int(sc.sc_fire_now.value),
                int(sc.o_sc_value_zero.value),
            )
        self.dut._log.info(
            "c%d head=%d@%#x valid=%d retire=%s hold=%d empty=%d shield=%d/%d "
            "pending=%d/%d sel=%x/%x armed=%d/%d inhibit=%d save=%d/%d",
            self.cycle,
            int(r.head_idx.value),
            int(r.head_pc.value),
            int(r.head_valid.value),
            [hex(pc) for pc in commits],
            int(r.i_commit_hold.value),
            int(cpu.sq_committed_empty_for_trap.value),
            int(cpu.amo_at_head_shield_q.value),
            int(cpu.trap_amo_shield.value),
            int(t.m_int_pending.value),
            int(t.s_int_pending.value),
            int(t.m_int_sel.value),
            int(t.s_int_sel.value),
            int(t.m_take_armed_q.value),
            int(t.s_take_armed_q.value),
            int(t.mret_interrupt_inhibit.value),
            m,
            s,
        )
        if m or s:
            assert m + s == 1 and self.saved is None
            mode = "m" if m else "s"
            entry = (
                int(t.o_trap_cause.value),
                int(t.o_trap_value.value),
                int(t.o_trap_pc.value),
            )
            self.saved = (mode, entry, int(t.o_trap_target.value))
            self.before_edge = None

    async def first_save(self, limit: int = 256) -> tuple[str, Trap, int]:
        """Match the save request to its CSR writes and privilege transition."""
        while self.saved is None:
            assert self.cycle < self.trigger + limit - 1, "no trap after valid stimulus"
            await self.step()
        mode, entry, target = self.saved
        other = "s" if mode == "m" else "m"
        assert self.bank(mode) == entry
        assert self.bank(other) == self.snapshot[other]
        assert int(self.cpu.csr_priv.value) == (3 if mode == "m" else 1)
        self.dut._log.info(
            "c%d first %s (%#x, %#x, %#x) -> %#x", self.cycle, mode, *entry, target
        )
        return self.saved

    async def handler_data(self) -> tuple[int, int]:
        """Let the handler report t0 and the doubleword at a0 via MMIO."""
        value = await self.until_write(self.device_base + 24, 1024)
        (t0,) = [v for _, a, v in self.effects if a == self.device_base + 16]
        assert self.reg(5) == t0
        self.dut._log.info("handler t0=%d A=%d writes=%s", t0, value, self.effects)
        return t0, value


class AtomicBeforeTimerError(AssertionError):
    """A queued atomic retired between a waiting WFI and its timer interrupt."""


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
    saved = await b.first_save()
    data = await b.handler_data()
    if saved == ("m", (IRQ | 7, 0, pc + 8), MTVEC) and b.retired == [pc, pc + 4]:
        if successor == atomic(3, 5, 10, 6) and data == (1, 41):
            assert all(addr != DATA for _, addr, _ in b.effects)
            raise AtomicBeforeTimerError("SC.D returned failure before MTIP")
        if successor == atomic(0, 5, 10, 6) and data == (41, 42):
            # A is write-back DDR. The handler load sees the dirty cache line.
            raise AtomicBeforeTimerError("AMOADD.D updated A before MTIP")
    assert saved == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert b.retired == [pc] and data == (99, 41)
    assert all(addr != DATA for _, addr, _ in b.effects)


@cocotb.test(expect_error=AtomicBeforeTimerError)
async def wfi_wake_before_sc(dut: Any) -> None:
    """Take MTIP before a queued SC.D without a reservation."""
    await wake_with_successor(dut, atomic(3, 5, 10, 6))


@cocotb.test(expect_error=AtomicBeforeTimerError)
async def wfi_wake_before_amoadd(dut: Any) -> None:
    """Take MTIP before a queued AMOADD.D changes memory."""
    await wake_with_successor(dut, atomic(0, 5, 10, 6))


@cocotb.test()
async def wfi_wake_before_addi(dut: Any) -> None:
    """Take MTIP before a queued ADDI writes its destination."""
    await wake_with_successor(dut, addi(5, 5, 1))


class AtomicBeforeSoftwareInterruptError(AssertionError):
    """An atomic retires before SSI enabled by sie during store drain."""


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
    saved = await b.first_save(w + 1024 - b.trigger)
    assert sum(a == B for _, _, a, *_ in b.transactions) == 1
    assert cpu.sq_committed_empty_for_trap.value
    data = await b.handler_data()
    dut._log.info("t2=%d B=%d", b.reg(7), b.reg(9))
    assert (b.reg(7), b.reg(9)) == (0, 0)
    if (
        not warm
        and allocated
        and saved == ("s", (IRQ | 1, 0, pc + 8), STVEC)
        and b.retired == [pc, pc + 4]
        and data == (41 if amo else 0, 42)
    ):
        raise AtomicBeforeSoftwareInterruptError("atomic updated A before SSI")
    assert saved == ("s", (IRQ | 1, 0, pc + 4), STVEC)
    assert data == (99, 41) and b.retired == [pc]


@cocotb.test(expect_error=AtomicBeforeSoftwareInterruptError)
async def sie_enable_before_sc(dut: Any) -> None:
    """Take SSI before SC.D with an older cold store."""
    await enable_ssi(dut)


@cocotb.test()
async def sie_enable_before_sc_drained(dut: Any) -> None:
    """Take SSI before SC.D after the store drains."""
    await enable_ssi(dut, warm=True)


@cocotb.test(expect_error=AtomicBeforeSoftwareInterruptError)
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


class RetainedExternalFirstError(AssertionError):
    """A retained SEI enters S before a newly eligible M timer interrupt."""


async def machine_before_supervisor(dut: Any, *, sret: bool, retained: bool) -> None:
    """Make STI and SEI eligible together with or without a retained SEI."""
    b = TrapBench(dut)
    clear = 0x1200
    pc = clear + 16
    resume = USER if sret else pc + 4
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
    if sret:
        assert t.mret_interrupt_inhibit.value
        await b.step()
        assert not t.mret_interrupt_inhibit.value
    else:
        assert (
            cpu.csr_sstatus_sie_direct.value
            and cpu.csr_irq_update_q.value
            and cpu.flush_all.value
        )
    assert t.m_int_pending_comb.value and t.s_int_pending_comb.value
    await b.step()
    assert t.m_int_pending.value and t.s_int_pending.value
    assert int(t.m_int_cause.value) == IRQ | 5 and int(t.s_int_cause.value) == IRQ | 9
    if not retained:
        assert not t.m_take_armed_q.value and not t.s_take_armed_q.value
        await b.step()
        assert t.m_take_armed_q.value and t.s_take_armed_q.value
    saved = await b.first_save(edge + 256 - b.trigger)
    assert b.retired == expected_retired
    assert int(cpu.csr_s_pending.value) == 6
    if retained and saved == ("s", (IRQ | 9, 0, resume), STVEC + 36):
        raise RetainedExternalFirstError("SEI saved first while STI targeted M")
    assert saved == ("m", (IRQ | 5, 0, resume), MTVEC + 20)
    assert (int(cpu.csr_mstatus.value) >> 11) & 3 == (0 if sret else 1)


@cocotb.test(expect_error=RetainedExternalFirstError)
async def retained_sei_vs_sti_on_sret(dut: Any) -> None:
    """Take the M timer interrupt before a retained SEI on return to U."""
    await machine_before_supervisor(dut, sret=True, retained=True)


@cocotb.test()
async def fresh_sei_vs_sti_on_sret(dut: Any) -> None:
    """Check M priority on SRET with no retained S request."""
    await machine_before_supervisor(dut, sret=True, retained=False)


@cocotb.test(expect_error=RetainedExternalFirstError)
async def retained_sei_vs_sti_on_sie_set(dut: Any) -> None:
    """Take the M timer interrupt before a retained SEI on enabling SIE."""
    await machine_before_supervisor(dut, sret=False, retained=True)


@cocotb.test()
async def fresh_sei_vs_sti_on_sie_set(dut: Any) -> None:
    """Check M priority on enabling SIE with no retained S request."""
    await machine_before_supervisor(dut, sret=False, retained=False)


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


class SkippedWfiError(AssertionError):
    """An MSI enabled by mie advances past WFI and counts it before execution."""


@cocotb.test(expect_error=SkippedWfiError)
async def mie_enable_before_wfi(dut: Any) -> None:
    """Check the return PC and minstret when MSIE is enabled before WFI."""
    b = TrapBench(dut)
    # Read minstret in the first handler instruction, after the count pipeline drains.
    b.program([csr(8, 0, 0xB02, 2), store(8, 1, 16, 3), 0x6F], MTVEC)
    pc, allocated = await enable_msi(b, WFI)
    if allocated:
        assert b.cpu.rob_head_is_wfi.value and int(b.cpu.rob_trap_cause.value) == 0
        assert int(b.rob.serial_state.value) == 0
    saved = await b.first_save()
    assert b.retired == [pc]
    count = await b.until_write(b.device_base + 16, 1024)
    expected = len(b.setup) + 1
    dut._log.info("handler minstret=%d expected=%d", count, expected)
    if (
        allocated
        and saved == ("m", (IRQ | 3, 0, pc + 8), MTVEC)
        and count == expected + 1
    ):
        raise SkippedWfiError("MSI skipped and counted the uncommitted WFI")
    assert saved == ("m", (IRQ | 3, 0, pc + 4), MTVEC)
    assert count == expected


class LrFaultBeforeMsiError(AssertionError):
    """A misaligned LR.D takes its address fault ahead of the newly enabled MSI."""


@cocotb.test(expect_error=LrFaultBeforeMsiError)
async def mie_enable_before_misaligned_lr(dut: Any) -> None:
    """Take MSI before LR.D can report a misaligned address."""
    b = TrapBench(dut)
    b.setup += [addi(10, 10, 1), addi(6, 0, 99)]
    pc, allocated = await enable_msi(b, atomic(2, 6, 10))
    assert b.reg(10) == DATA + 1 and b.reg(6) == 99
    if allocated:
        assert b.rob.head_is_lr.value and b.cpu.rob_head_is_amo.value
    saved = await b.first_save()
    assert b.retired == [pc] and b.reg(6) == 99
    assert all(addr < DATA for _, _, addr, *_ in b.transactions)
    if allocated and saved == ("m", (4, DATA + 1, pc + 4), MTVEC):
        raise LrFaultBeforeMsiError("misaligned LR.D reported cause 4 before MSI")
    assert saved == ("m", (IRQ | 3, 0, pc + 4), MTVEC)


class SsiBeforeOverflowError(AssertionError):
    """SSI enters S before a pending M counter overflow when STIP clears."""


@cocotb.test(expect_error=SsiBeforeOverflowError)
async def lcofi_before_ssi_on_timer_rollover(dut: Any) -> None:
    """Keep M priority on return to U when STIP clears and LCOFIP stays set."""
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
    dut.i_mtime.value = 0
    await b.step()  # T+1
    assert t.m_take_armed_q.value and t.s_take_armed_q.value
    assert (
        int(f.mip.value) == 0x2002 and t.lcof_m_enabled.value and t.ssip_s_enabled.value
    )
    assert not b.rob.head_valid.value and cpu.sq_committed_empty_for_trap.value
    dut._log.info(
        "T=%d mip=%#x after wrap, M/S ready=%d/%d",
        sample,
        int(f.mip.value),
        int(t.m_int_take_ready.value),
        int(t.s_int_take_ready.value),
    )
    dut.i_mtime.value = 1
    saved = await b.first_save()
    assert not b.retired and b.reg(5) == 99
    if b.cycle == sample + 2 and saved == ("s", (IRQ | 1, 0, USER), STVEC):
        raise SsiBeforeOverflowError("SSI entered S while LCOFI targeted M")
    assert saved == ("m", (IRQ | 13, 0, USER), MTVEC)
    assert (int(cpu.csr_mstatus.value) >> 11) & 3 == 0
