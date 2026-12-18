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

"""Sweep MTIP around retirement with the real ROB, store buffer and caches."""

from collections import Counter, deque
from typing import Any

import cocotb
from cocotb.handle import Force, Release
from cocotb_tests.integration.memory_order import SPIN
from cocotb_tests.integration.test_cpu_top import (
    DATA,
    MTVEC,
    TrapBench,
    addi,
    csr,
    load,
    store,
    write_csr,
)
from cocotb_tests.integration.test_cpu_top_writethrough import atomic
from encoders.instruction_encode import enc_b, enc_i, enc_lui, enc_mret

SC_ADDR = 0x5000
GATE_ADDR = 0x6000
MSCRATCH = 0x340
MTIP = 2
TIMER_CAUSE = (1 << 63) | 7
M_BEFORE = (0, 0x110, 0)
S_BEFORE = (0, 0, 0)
FENCE = 0x0FF0000F  # fence iorw, iorw
STORE_OFFSETS = (0x100, 0x140, 0x180, 0x1C0)
FULL = len(STORE_OFFSETS)
PROFILES = (
    # LR needs drained stores before taking its reservation. Keep LR/ADDI/SC
    # adjacent to reproduce the deferred SC race.
    ("uncached_sc", 0),
    ("cached_store", FULL),
    ("mmio_load", FULL),
    ("csr_write", 1),
)
ARRIVAL_OFFSETS = range(-8, 25)
TAKE_LIMIT = 384
FINISH_LIMIT = 1024
Store = tuple[int, int, int]  # address, byte mask, data


class ArrivalBench(TrapBench):
    """Track retirement and physical effects from reset through handler return."""

    def __init__(self, dut: Any, head: str, stores: int) -> None:
        """Build the same program for the reference, held and withdrawn runs."""
        super().__init__(dut)
        self.head = head
        self.older_stores = stores
        self.always_ready = True
        self.write_latency = 18
        self.read_delay = lambda addr: self.read_latency.get(addr, 5)
        self.wrapper = self.cpu.u_tomasulo
        self.store_credit = dut.hart.coherent_store_ready
        self.l1d = dut.hart.gen_coherent_tier.hart_cache.l1d
        self.installs: Counter[Store] = Counter()
        self.cached_stores: dict[int, Store] = {}
        self.readback: dict[int, int] = {}
        self.csr_writes: list[int] = []
        self.phases: set[str] = set()
        self.trace: deque[tuple[int, int, int, bool, bool, bool, bool]] = deque(
            maxlen=12
        )
        self.next_pc = self.boot
        self.predecessor_cycle = 0
        self.save_cycle = 0
        self.spin_cycle = 0
        self.arrival_count = -1
        self.arrival: int | None = None
        self.release_cycle = 0
        self.withdraw = False
        self.program([41], SC_ADDR)
        self.program([41], GATE_ADDR)
        gate = SC_ADDR if head == "uncached_sc" else GATE_ADDR
        self.read_latency[gate] = 24
        self.read_latency[self.device_base + 4] = 24
        self.setup = [
            enc_lui(1, self.device_base >> 12),
            enc_i(1, 1, 1, 10),  # slli x10, x1, 1 (DDR)
            enc_lui(12, gate >> 12),
            *write_csr(0x305, MTVEC),
            *write_csr(0x343, M_BEFORE[1]),  # seed mtval
            *write_csr(0x304, 128),  # mie.MTIE
            *write_csr(0x300, 8),  # mstatus.MIE
        ]
        self.program([enc_mret()], MTVEC)
        self.body: list[int] = []
        body_pc = self.boot + 4 * len(self.setup)
        # Each older store occupies a distinct write-buffer sector.
        for index, offset in enumerate(STORE_OFFSETS[:stores]):
            addr, value = DATA + offset, 71 + index
            pc = body_pc + 4 * (len(self.body) + 1)
            self.cached_stores[pc] = (addr, 0xFF, value)
            self.body += [addi(7, 0, value), store(7, 10, offset, 3)]
        self.predecessor_pc = body_pc + 4 * (len(self.body) + 1)
        self.head_pc = self.predecessor_pc + 4
        self.retry_pc = None
        if head == "uncached_sc":
            self.body += [
                atomic(2, 11, 12),  # lr.d x11, (x12)
                addi(11, 11, 1),
                atomic(3, 5, 12, 11),  # sc.d x5, x11, (x12)
                enc_b(0, 5, 1, -12),  # bne x5, x0, back to LR
            ]
            self.retry_pc = self.head_pc + 4
            self.readback[8] = 42
        else:
            instruction = {
                "cached_store": store(14, 10, 0, 3),
                "mmio_load": load(8, 1, 4, 4),  # destructive byte read
                "csr_write": csr(8, 14, MSCRATCH),
            }[head]
            self.body += [load(13, 12, 0, 3), addi(14, 13, 1), instruction]
            if head == "cached_store":
                self.cached_stores[self.head_pc] = (DATA, 0xFF, 42)
        self.body.append(FENCE)
        if head == "uncached_sc":
            self.body.append(load(8, 12, 0, 3))
        for reg, (addr, _, value) in enumerate(self.cached_stores.values(), 16):
            self.body.append(load(reg, 10, addr - DATA, 3))
            self.readback[reg] = value
        self.spin_pc = body_pc + 4 * len(self.body)
        self.body.append(SPIN)

    def sc_writes(self) -> list[int]:
        """Return the uncached SC payloads accepted by the AXI memory model."""
        return [value for _, addr, value in self.effects if addr == SC_ADDR]

    def observe(self) -> None:
        """Sample array installs, architectural retirement and trap save."""
        cpu, r, t = self.cpu, self.rob, self.trap
        count = int(self.wrapper.wbuf_count.value)
        head_pc = int(r.head_pc.value) if r.head_valid.value else 0
        drain = bool(cpu.atomic_drain_wait_q.value)
        armed = bool(cpu.int_take_armed.value)
        held = bool(cpu.atomic_start_hold_q.value)
        shield = bool(cpu.device_read_shield_q.value)
        state = head_pc, count, drain, armed, held, shield
        if not self.trace or self.trace[-1][1:] != state:
            self.trace.append((self.cycle, *state))
        if self.cycle == self.arrival:
            self.arrival_count = count
            if head_pc == self.head_pc:
                self.phases.add("arrival at head")
        if self.arrival is not None and self.cycle >= self.arrival:
            if armed:
                self.phases.add("armed")
                if count:
                    self.phases.add("armed with buffered stores")
                if self.withdraw and self.cycle == self.arrival + 2:
                    self.phases.add("withdrawn while armed")
                    if held:
                        self.phases.add("withdrawn during atomic hold")
            if head_pc == self.head_pc and shield:
                self.phases.add("device shield")
            if head_pc == self.head_pc and held:
                self.phases.add("atomic hold")
            if (
                head_pc == self.head_pc
                and drain
                and not armed
                and cpu.uncached_store_pending.value
                and cpu.defer_atomic_start.value
            ):
                self.phases.add("deferred SC before arming")
            if self.arrival_count > count > 0:
                self.phases.add("draining")
        if self.l1d.store_pop.value:
            self.installs[
                (
                    int(self.l1d.pending_addr_q.value),
                    int(self.l1d.pending_mask_q.value),
                    int(self.l1d.pending_data_q.value) & (2**64 - 1),
                )
            ] += 1
        if cpu.csr_commit_fire.value and int(self.file.i_csr_address.value) == MSCRATCH:
            self.csr_writes.append(self.cycle)

        # Raw ROB offers on the trap edge are squashed by the next cycle's
        # flush. The registered commit interface qualifies both lanes.
        for pc in self.committed_pcs():
            self.retire(pc)

        m, s = bool(t.o_trap_save_m.value), bool(t.o_trap_save_s.value)
        if m or s:
            assert self.arrival is not None and self.cycle >= self.arrival
            assert m and not s and not self.withdraw and self.saved is None
            entry = (
                int(t.o_trap_cause.value),
                int(t.o_trap_value.value),
                int(t.o_trap_pc.value),
            )
            self.saved = ("m", entry, int(t.o_trap_target.value))
            assert self.saved == ("m", (TIMER_CAUSE, 0, self.next_pc), MTVEC), (
                self.saved,
                hex(self.next_pc),
            )
            self.save_cycle = self.cycle
            self.spin_cycle = 0  # Require main-program retirement again after MRET.
            assert cpu.sq_committed_empty_for_trap.value
            assert self.installs == Counter(
                self.cached_stores[pc]
                for pc in self.retired
                if pc in self.cached_stores
            ), "cached effects did not match the retired stores at trap entry"
            subject_retired = self.head_pc in self.retired
            if self.head == "uncached_sc":
                assert self.sc_writes() == ([42] if subject_retired else [])
            if self.head == "mmio_load":
                assert self.pops == int(subject_retired)
            if self.head == "csr_write":
                assert len(self.csr_writes) == int(subject_retired)

    def retire(self, pc: int) -> None:
        """Predict the next main-program PC from the instruction just retired."""
        if pc == MTVEC and self.saved is not None:
            return
        assert pc == self.next_pc, (hex(pc), hex(self.next_pc))
        if pc == self.spin_pc:
            if not self.spin_cycle:
                self.spin_cycle = self.cycle
            return
        self.retired.append(pc)
        if pc == self.predecessor_pc and not self.predecessor_cycle:
            self.predecessor_cycle = (
                self.cycle - 1
            )  # registered commit reports the prior decision
        # SC branches back only after a failed attempt. A successful uncached
        # SC must finish the external write before it or the branch can retire.
        self.next_pc = (
            pc - 12 if pc == self.retry_pc and not self.sc_writes() else pc + 4
        )

    async def run(
        self, arrival: int | None = None, *, withdraw: bool = False, release: int = 0
    ) -> None:
        """Hold MTIP through the save edge, or drop it after two sampled edges."""
        self.arrival = arrival
        self.withdraw = withdraw
        self.release_cycle = release
        await self.start(self.body)
        if self.older_stores:
            self.store_credit.value = Force(0)
        try:
            while self.cycle < (arrival or self.reset_cycle) + FINISH_LIMIT:
                # Calibrate credit release on the reference run. Every replay
                # releases at that same cycle, independent of trap progress.
                if (
                    self.older_stores
                    and self.release_cycle == 0
                    and int(self.wrapper.wbuf_count.value) == self.older_stores
                ):
                    self.release_cycle = self.cycle + 36
                if self.cycle == self.release_cycle:
                    self.store_credit.value = Release()
                if self.cycle + 1 == arrival:
                    self.dut.i_interrupts.value = MTIP
                if arrival is not None:
                    if withdraw and self.cycle == arrival + 1:
                        self.dut.i_interrupts.value = 0
                    if not withdraw and self.saved is None:
                        assert self.cycle < arrival + TAKE_LIMIT, (
                            "timer interrupt never taken"
                        )
                await self.step()
                if self.cycle == self.save_cycle:
                    self.dut.i_interrupts.value = 0
                    assert self.saved is not None
                    assert (
                        self.bank("m") == self.saved[1] and self.bank("s") == S_BEFORE
                    )
                quiet_since = max(self.spin_cycle, (arrival or 0) + 2)
                if (
                    self.spin_cycle
                    and self.cycle >= quiet_since + 24
                    and (arrival is None or withdraw or self.saved)
                ):
                    break
            else:
                raise AssertionError("main program did not complete")
            self.check_effects()
        except AssertionError as exc:
            exc.add_note(
                f"{self.head=} {self.older_stores=} {arrival=} {withdraw=} "
                f"release={self.release_cycle} cycle={self.cycle} "
                f"head instruction={self.head_pc:#x} effects={self.effects} "
                f"installs={self.installs} state (cycle, head, count, drain, armed, "
                f"atomic hold, device shield)={list(self.trace)}"
            )
            raise
        finally:
            self.dut.i_interrupts.value = 0
            if self.older_stores:
                self.store_credit.value = Release()

    def check_effects(self) -> None:
        """Check the whole run, including replay and the quiet interval at the end."""
        took = self.arrival is not None and not self.withdraw
        assert bool(self.saved) == took
        if not took:
            assert self.bank("m") == M_BEFORE and self.bank("s") == S_BEFORE
        expected_writes = []
        if self.head == "uncached_sc":
            expected_writes.append((SC_ADDR, 42))
            assert self.reg(5) == 0
        else:
            assert self.retired.count(self.head_pc) == 1
        assert Counter((addr, value) for _, addr, value in self.effects) == Counter(
            expected_writes
        )
        expected_addresses = Counter(addr for addr, _ in expected_writes)
        assert Counter(addr for _, addr in self.completed_writes) == expected_addresses
        assert not self.aw and not self.w
        assert self.cpu.sq_committed_empty_for_trap.value
        assert self.installs == Counter(self.cached_stores.values())
        assert self.pops == int(self.head == "mmio_load")
        assert len(self.csr_writes) == int(self.head == "csr_write")
        if self.head == "mmio_load":
            assert self.reg(8) == 0xA5
        if self.head == "csr_write":
            assert self.reg(8) == 0 and int(self.file.mscratch.value) == 42
        for reg, value in self.readback.items():
            assert self.reg(reg) == value, (reg, self.reg(reg), value)


@cocotb.test()
async def timer_interrupt_arrival_sweep(dut: Any) -> None:
    """Shift the first MTIP sample one edge at a time around the preceding commit."""
    for head, stores in PROFILES:
        reference = ArrivalBench(dut, head, stores)
        await reference.run()
        anchor, release = reference.predecessor_cycle, reference.release_cycle
        assert anchor + ARRIVAL_OFFSETS.start > reference.reset_cycle
        assert bool(release) == bool(stores)
        phases: set[str] = set()
        occupancies: set[int] = set()
        max_take = 0
        for offset in ARRIVAL_OFFSETS:
            for withdraw in (False, True):
                trial = ArrivalBench(dut, head, stores)
                await trial.run(anchor + offset, withdraw=withdraw, release=release)
                phases.update(trial.phases)
                occupancies.add(trial.arrival_count)
                if trial.save_cycle:
                    max_take = max(max_take, trial.save_cycle - anchor - offset + 1)
        dut._log.info(
            "%s with %d older stores: reference=%d, release=%d, occupancies=%s, "
            "max take=%d, phases=%s",
            head,
            stores,
            anchor,
            release,
            sorted(occupancies),
            max_take,
            sorted(phases),
        )
        assert stores in occupancies, (head, stores, occupancies)
        assert {"armed", "withdrawn while armed", "arrival at head"} <= phases, (
            head,
            stores,
            phases,
        )
        if head == "uncached_sc":
            assert {
                "atomic hold",
                "deferred SC before arming",
                "device shield",
                "withdrawn during atomic hold",
            } <= phases
        if head == "mmio_load":
            assert "device shield" in phases
        if stores:
            assert "armed with buffered stores" in phases, (head, stores, phases)
        if stores == FULL:
            assert occupancies == set(range(FULL + 1)), (head, occupancies)
            assert "draining" in phases, (head, stores, phases)
