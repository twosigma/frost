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
WFI = 0x10500073
FENCE_I = 0x0000100F
DATA = 0x80000000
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
        self.atomic_started = False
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
        if not self.trigger:
            assert not (m or s), (
                f"trap before stimulus at {self.cycle}: {int(t.o_trap_cause.value):#x}"
            )
            return
        self.atomic_started |= bool(
            cpu.coherent_atomic_active.value
            or cpu.u_tomasulo.sc_pending_unit_inst.sc_fire_now.value
        )
        commits = []
        if cpu.rob_commit_valid_raw.value:
            commits.append(int(r.head_pc.value))
        if cpu.rob_commit_2_valid_raw.value:
            commits.append(int(r.head_next_pc.value))
        self.retired.extend(commits)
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
    assert saved == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert not b.atomic_started and b.retired == [pc]
    assert data == (99, 41)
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


async def enable_ssi_before_atomic(dut: Any, *, sc: bool) -> None:
    """Enable a pending supervisor interrupt with an older cold store draining."""
    b = TrapBench(dut)
    start = 0x1200
    b.setup += [
        addi(11, 10, 64),
        addi(6, 0, 42 if sc else 1),
        addi(7, 0, 55),
        *write_csr(0x303, 2),  # Delegate SSI.
        *write_csr(0x344, 2),  # Set SSIP while SSIE is clear.
        *write_csr(0x341, start),
        *write_csr(0x300, 0x802),  # MPP=S, SIE=1
    ]
    prefix = [atomic(2, 28, 10)] if sc else []  # Reserve the target for SC.D.
    prefix.append(store(0, 11, 0, 3))
    pc = start + 4 * len(prefix)
    b.program(
        prefix + [csr(7, 2, 0x104, 6), atomic(3 if sc else 0, 5, 10, 6), FENCE_I, 0x6F],
        start,
    )
    await b.start([MRET])
    r, cpu = b.rob, b.cpu
    await b.wait_for(
        lambda: bool(r.head_valid.value) and int(r.head_pc.value) == pc, "sie at head"
    )
    assert int(cpu.csr_priv.value) == 1 and cpu.csr_sstatus_sie_direct.value
    assert int(cpu.csr_s_pending.value) == 1 and not cpu.csr_mie.value
    b.arm(m=(*M_SEED[:2], start))
    await b.wait_for(lambda: bool(b.trap.s_take_armed_q.value), "armed SSI")
    assert not cpu.sq_committed_empty_for_trap.value
    assert r.head_valid.value and int(r.head_pc.value) == pc + 4
    assert bool(cpu.u_tomasulo.lq_reservation_valid.value) == sc
    assert await b.first_save() == ("s", (IRQ | 1, 0, pc + 4), STVEC)
    assert not b.atomic_started and b.retired == [pc]
    assert await b.handler_data() == (99, 41)
    assert b.reg(7) == 0  # The handler sees the retired CSR's old sie.


@cocotb.test()
async def sie_enable_before_sc(dut: Any) -> None:
    """Take SSI before a reserved SC.D with an older cold store."""
    await enable_ssi_before_atomic(dut, sc=True)


@cocotb.test()
async def sie_enable_before_amoadd(dut: Any) -> None:
    """Take SSI before AMOADD.D with an older cold store."""
    await enable_ssi_before_atomic(dut, sc=False)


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
    assert await b.first_save() == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert b.retired == [pc] and not b.cpu.coherent_atomic_active.value
    assert await b.handler_data() == (41, 42)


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
    assert await b.first_save() == ("m", (IRQ | 7, 0, pc + 4), MTVEC)
    assert b.retired == [pc]
    assert await b.handler_data() == (41, 42)
