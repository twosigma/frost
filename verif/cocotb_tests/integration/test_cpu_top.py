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

"""Check memory, trap ownership and hart recovery through cpu_top."""

from typing import Any

import os

from collections import Counter, deque
from collections.abc import Callable

import cocotb
from cocotb.handle import Force, Release
from cocotb.triggers import Timer
from cocotb_tests.cache.l2_index import l2_alias

from cocotb_tests.integration.memory_order import (
    DELAYS,
    NOP,
    SPIN,
    Trace,
    put,
    signals,
    word,
)
from encoders.instruction_encode import enc_amoadd_w

from cocotb_tests.rvy_pointers import rvy_pointer_instructions
from config import RVY_TAG_TABLE


NORMAL_CACHE = os.environ.get("FROST_TEST_NORMAL_CACHE") == "1"
DATA = 0x80000000
# System.step takes an AR, AW or W on every fifth, seventh or third cycle since
# reset, so the three patterns together repeat after 105 cycles. A wait of a
# multiple of this (start_with_memory) leaves the program's first access as far
# from the next ready cycle as it was without the wait.
READY_PHASE = 5 * 7 * 3
# With RVY's tag table a main memory reply reaches the home two cycles later:
# frost_tag_controller registers it in its request's slot (seen_q) and then
# registers the answer with the tags (o_home_resp_valid). A test that wants a
# reply in the core on a given cycle gives the bus reply that much earlier. It
# is an input of the schedule only; the cycles that the tests check stay.
TAG_TABLE_LATENCY = 2 if RVY_TAG_TABLE else 0
MTVEC = 0x1400
STVEC = 0x1600
M_SEED = (5, 0x110, 0x220)
S_SEED = (6, 0x330, 0x440)
Trap = tuple[int, int, int]
WRITE_RESPONSE_DELAY = 43
BRAM_END = 0x40000  # end of the low BRAM data window


def pointers(*registers: int) -> list[int]:
    """Make the addresses in registers pointers with RVY (x31 is scratch).

    FROST's RVY build resets in capability mode with PCC and mtvec holding the
    Infinite capability. The base of every load, store, LR, SC and AMO, the
    target of a JALR and a value written whole to mtvec, mepc or dpc must then
    be a tagged capability, while LUI, ADDI and the shifts give untagged integers
    (riscv-cheri, "Changes to Existing RISC-V Base ISA Instructions"). The
    sequence derives each pointer from PCC. Without RVY it is empty, so the
    instruction streams are those of the integer build.
    """
    return rvy_pointer_instructions(31, registers)


def addi(rd: int, rs: int, imm: int) -> int:
    """Encode an ADDI instruction."""
    return ((imm & 0xFFF) << 20) | (rs << 15) | (rd << 7) | 0x13


def load(rd: int, rs: int, offset: int, size: int) -> int:
    """Encode a load instruction."""
    return ((offset & 0xFFF) << 20) | (rs << 15) | (size << 12) | (rd << 7) | 3


def store(rs: int, base: int, offset: int, size: int) -> int:
    """Encode a store instruction."""
    return (
        (((offset >> 5) & 0x7F) << 25)
        | (rs << 20)
        | (base << 15)
        | (size << 12)
        | ((offset & 31) << 7)
        | 0x23
    )


def csr(rd: int, rs: int, number: int, operation: int = 1) -> int:
    """Encode a CSR instruction."""
    return (number << 20) | (rs << 15) | (operation << 12) | (rd << 7) | 0x73


def write_csr(number: int, value: int) -> list[int]:
    """Write a small nonnegative constant via x28."""
    upper = (value + 0x800) >> 12
    prefix = [(upper << 12) | (28 << 7) | 0x37] if upper else []
    return prefix + [addi(28, 28 if upper else 0, value), csr(0, 28, number)]


class System:
    """Drive the public interfaces and track external transactions."""

    def __init__(self, dut: Any, boot: int = 0x1000, coherence: bool = False) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut
        self.boot = boot
        self.coherence = coherence
        self.always_ready = False
        self.coherent_requests: list[tuple[int, int]] = []
        self.coherent_responses: list[tuple[int, int, int]] = []
        self.before_edge: Callable[[], None] | None = None
        self.fast_axi = False
        self.cycle = 0
        self.memory: dict[int, int] = {}
        self.aw: deque[tuple[int, int, int, int]] = deque()
        self.w: deque[tuple[int, int]] = deque()
        self.reads: list[tuple[int, int, int, int]] = []
        self.hold_reads = False
        self.replies: list[tuple[int, int, int, int]] = []
        self.r: tuple[int, int, int, int] | None = None
        self.b: tuple[int, int, int, int] | None = None
        self.transactions: list[tuple[int, str, int, int, int, int]] = []
        self.completed_writes: list[tuple[int, int]] = []
        self.effects: list[tuple[int, int, int]] = []
        self.read_latency: dict[int, int] = {}
        self.accepted_read: tuple[int, int] | None = None
        self.error_reads: set[int] = set()
        self.error_writes: set[int] = set()
        self.error_status = 2  # SLVERR
        # Directed schedules count extra stalls from the first valid AR and
        # response latency from acceptance. Keep the original defaults otherwise.
        self.ar_stalls: int | None = None
        self.ar_waited = 0
        self.read_delay: Callable[[int], int] | None = None
        self.write_latency = WRITE_RESPONSE_DELAY
        self.write_masks: list[int] = []
        self.pops = 0
        self.held: dict[str, tuple[int, ...]] = {}
        self.allow_fatal = False
        self.device_registers: set[int] = set()
        self.device_base = 0x40000000

    def program(self, instructions: list[int], addr: int | None = None) -> None:
        """Write instruction words into the external memory model."""
        addr = self.boot if addr is None else addr
        for instruction in instructions:
            for byte in instruction.to_bytes(4, "little"):
                self.memory[addr] = byte
                addr += 1

    async def reset(self, *, haltreq: bool = False) -> None:
        """Reset the device, optionally holding a halt request through release."""
        inputs = dict(
            rst=1,
            axi_rst=1,
            boot_addr=self.boot,
            interrupts=0,
            seip=0,
            mtime=0,
            disable_branch_prediction=0,
            dbg_haltreq=int(haltreq),
            dbg_go=0,
            dbg_go_addr=0,
            dbg_data=0,
            # No Debug-Mode instruction-copy writes are outstanding.
            imem_sync_done=1,
            coherent_req_valid=int(not self.coherence),
            coherent_req_write=1,
            coherent_req_addr=0x80004000,
            coherent_req_wdata=123,
            coherent_req_wstrb=0xFFFFFFFF,
            coherent_req_id=3,
            axi_rvalid=0,
            axi_rid=0,
            axi_rdata=0,
            axi_rresp=0,
            axi_rlast=1,
            axi_ruser=0,
            axi_bvalid=0,
            axi_bid=0,
            axi_bresp=0,
            axi_buser=0,
            axi_arready=0,
            axi_awready=0,
            axi_wready=0,
        )
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        for _ in range(5):
            await self.step(reset=True)
        # Fatal state clears synchronously; the previous test may have left it
        # asserted before the first reset edge.
        assert not int(self.dut.o_fatal_error.value)
        self.dut.i_rst.value = 0
        self.dut.i_axi_rst.value = 0

    def memory_served(self) -> bool:
        """Return whether main memory takes requests.

        With RVY's tag table that is once every tag is clear. A build that
        keeps the tags outside has no tag controller to wait for.
        """
        if not RVY_TAG_TABLE:
            return True
        controller = self.dut.cluster_memory.gen_tag_controller.tag_controller
        return bool(int(controller.o_ready.value))

    async def start_with_memory(self) -> None:
        """Hold the program's first bus read until main memory is served.

        The tag controller clears every capability tag after a CPU reset and
        takes no request before that. A directed schedule that bounds the time
        of a DDR access, or its order with an uncached one, starts after it.
        The bus takes nothing meanwhile and goes on in the same phase of its
        ready patterns, so the program runs as it would without the wait.
        Without the tag table this returns at once.
        """
        if self.memory_served():
            return
        assert not self.reads
        first, waited = self.cycle, self.ar_waited
        self.hold_reads = True
        while not self.memory_served() or (self.cycle - first) % READY_PHASE:
            await self.step()
        self.hold_reads = False
        self.ar_waited = waited

    async def step(self, reset: bool = False) -> None:
        """Advance one clock edge and sample the interface."""
        d = self.dut
        d.i_clk.value = 0
        self.cycle += 1
        self.accepted_read = None
        for name, period in (("ar", 5), ("aw", 7), ("w", 3)):
            getattr(d, f"i_axi_{name}ready").value = int(
                not reset
                and (self.fast_axi or self.always_ready or self.cycle % period == 0)
            )
        if self.ar_stalls is not None:
            d.i_axi_arready.value = int(not reset and self.ar_waited == self.ar_stalls)
        if self.hold_reads:
            d.i_axi_arready.value = 0
        if self.r is None:
            due = [r for r in self.reads if r[0] <= self.cycle]
            if due:
                self.r = max(due)  # Allow different IDs to complete out of order.
                self.reads.remove(self.r)
        if self.b is None and self.replies and self.replies[0][0] <= self.cycle:
            self.b = self.replies.pop(0)
        d.i_axi_rvalid.value = int(self.r is not None)
        if self.r:
            _, ident, value, status = self.r
            d.i_axi_rid.value = ident
            d.i_axi_rdata.value = value
            d.i_axi_rresp.value = status
        d.i_axi_bvalid.value = int(self.b is not None)
        if self.b:
            _, ident, status, _ = self.b
            d.i_axi_bid.value = ident
            d.i_axi_bresp.value = status
        await Timer(5, unit="ns")
        if self.before_edge:
            self.before_edge()
        if not self.coherence:
            assert not int(d.o_coherent_req_ready.value)
            assert not int(d.o_coherent_resp_valid.value)
            assert not int(d.o_coherent_resp_error.value)
        elif not reset:
            if int(d.i_coherent_req_valid.value) and int(d.o_coherent_req_ready.value):
                self.coherent_requests.append(
                    (int(d.i_coherent_req_id.value), int(d.i_coherent_req_addr.value))
                )
            if int(d.o_coherent_resp_valid.value):
                self.coherent_responses.append(
                    (
                        int(d.o_coherent_resp_id.value),
                        int(d.o_coherent_resp_rdata.value),
                        int(d.o_coherent_resp_error.value),
                    )
                )
        if not reset:
            assert self.allow_fatal or not int(d.o_fatal_error.value)
        for channel, fields in (
            ("ar", ("id", "addr", "len", "size", "cache", "prot")),
            ("aw", ("id", "addr", "len", "size", "cache", "prot")),
            ("w", ("data", "strb", "last")),
        ):
            valid = int(getattr(d, f"o_axi_{channel}valid").value)
            ready = int(getattr(d, f"i_axi_{channel}ready").value)
            payload = tuple(
                int(getattr(d, f"o_axi_{channel}{f}").value) for f in fields
            )
            if channel == "ar" and self.ar_stalls is not None:
                self.ar_waited = (
                    self.ar_waited + 1 if valid and not ready and not reset else 0
                )
            if not reset and channel in self.held:
                assert valid and payload == self.held[channel], channel
            if valid and not ready:
                self.held[channel] = payload
            else:
                self.held.pop(channel, None)
            if not valid or not ready:
                continue
            if channel == "ar":
                ident, addr, length, size, cache, prot = payload
                assert length == 0
                self.accepted_read = addr, ident
                self.transactions.append((self.cycle, "read", addr, size, cache, prot))
                value = sum(
                    self.memory.get((addr & ~63) + n, 0) << (8 * n) for n in range(64)
                )
                if addr == self.device_base + 4:
                    assert size == 0 and cache == 0
                    self.pops += 1
                    value = 0xA5 << 32
                status = self.error_status if addr in self.error_reads else 0
                latency = (
                    self.read_delay(addr)
                    if self.read_delay
                    else self.read_latency.get(
                        addr, 1 if self.fast_axi else 9 + ident % 11
                    )
                )
                self.reads.append((self.cycle + latency, ident, value, status))
            elif channel == "aw":
                ident, addr, length, size, cache, prot = payload
                assert length == 0
                self.transactions.append((self.cycle, "write", addr, size, cache, prot))
                self.aw.append((ident, addr, size, cache))
            else:
                assert payload[2] == 1
                self.w.append((payload[0], payload[1]))
        if self.aw and self.w:
            ident, addr, size, cache = self.aw.popleft()
            value, strb = self.w.popleft()
            expected = ((1 << (1 << size)) - 1) << (addr & 63)
            assert (strb & ~expected) == 0, (hex(addr), strb, expected)
            if cache != 15:
                assert strb == expected, (hex(addr), strb, expected)
            scalar = (value >> (8 * (addr & 63))) & ((1 << (8 << size)) - 1)
            self.effects.append((self.cycle, addr, scalar))
            self.write_masks.append(strb)
            status = self.error_status if addr in self.error_writes else 0
            # Low BRAM is memory even for the Device writes of an NC or IO page.
            # Any other Device write keeps its data only at a listed register.
            if status == 0 and (
                cache != 0 or addr < BRAM_END or addr in self.device_registers
            ):
                for n in range(64):
                    if (strb >> n) & 1:
                        self.memory[(addr & ~63) + n] = (value >> (8 * n)) & 255
            self.replies.append(
                (
                    self.cycle + (1 if self.fast_axi else self.write_latency),
                    ident,
                    status,
                    addr,
                )
            )
        if self.r and int(d.o_axi_rready.value):
            self.r = None
        if self.b and int(d.o_axi_bready.value):
            self.completed_writes.append((self.cycle, self.b[3]))
            self.b = None
        d.i_clk.value = 1
        await Timer(5, unit="ns")

    def committed_pcs(self) -> list[int]:
        """Return both retirement PCs in program order for this cycle."""
        valid = int(self.dut.o_debug_commit_valid.value)
        return [
            int(pc.value)
            for slot, pc in enumerate(
                (self.dut.o_debug_commit_pc, self.dut.o_debug_commit_2_pc)
            )
            if valid & (1 << slot)
        ]

    async def until_write(self, address: int, timeout: int = 20000) -> Any:
        """Check until write."""
        for _ in range(timeout):
            await self.step()
            found = [value for _, addr, value in self.effects if addr == address]
            if found:
                return found[-1]
        raise AssertionError(
            f"CPU did not write {address:#x}; transactions={self.transactions[-20:]}"
        )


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
        await self.start_with_memory()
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

    async def wait_for_save(self, limit: int = 256) -> tuple[str, Trap, int]:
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
            "c%d save %s (%#x, %#x, %#x) -> %#x", self.cycle, mode, *entry, target
        )
        return self.saved

    def rearm(self) -> None:
        """Watch the next entry with the first save intact and the same deadline."""
        assert self.saved is not None and self.before_edge is None
        mode, entry, _ = self.saved
        self.snapshot[mode] = entry
        self.saved = None
        self.retired.clear()
        self.before_edge = self.observe

    async def handler_data(self) -> tuple[int, int]:
        """Let the handler report t0 and the doubleword at a0 via MMIO."""
        value = await self.until_write(self.device_base + 24, 1024)
        (t0,) = [v for _, a, v in self.effects if a == self.device_base + 16]
        assert self.reg(5) == t0
        self.dut._log.info("handler t0=%d A=%d writes=%s", t0, value, self.effects)
        return t0, value


@cocotb.test()
async def boot_cache_narrow_mmio_fence_and_inactive_coherence(dut: Any) -> None:
    """Check boot cache narrow mmio fence and inactive coherence."""
    s = System(dut)
    s.program(
        [0x400000B7]
        + pointers(1)
        + [
            addi(2, 0, 0x5A),
            store(2, 1, 0, 0),
            0x0FF0000F,
            load(3, 1, 4, 4),
            store(3, 1, 0x10, 0),
            0x80000237,
            (32 << 20) | (4 << 15) | (1 << 12) | (4 << 7) | 0x13,
            (32 << 20) | (4 << 15) | (5 << 12) | (4 << 7) | 0x13,
        ]
        + pointers(4)
        + [
            load(5, 4, 0, 3),
            store(5, 1, 0x18, 3),
            addi(6, 0, 1),
            store(6, 1, 8, 0),
            0x0000006F,
        ]
    )
    cached_value = 0x8877665544332211
    for n in range(8):
        s.memory[0x80000000 + n] = (cached_value >> (8 * n)) & 255
    await s.reset()
    assert await s.until_write(0x40000008) == 1
    assert s.pops == 1
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000000] == 0x5A
    assert values[0x40000010] == 0xA5
    assert values[0x40000018] == cached_value
    pop_cycle = next(
        cycle
        for cycle, kind, addr, *_ in s.transactions
        if kind == "read" and addr == 0x40000004
    )
    first_b = next(cycle for cycle, addr in s.completed_writes if addr == 0x40000000)
    assert pop_cycle > first_b
    assert any(
        addr == 0x80000000 and size == 6 and cache == 15
        for _, kind, addr, size, cache, _ in s.transactions
        if kind == "read"
    )
    assert any(
        addr == s.boot
        and size == (5 if NORMAL_CACHE else 3)
        and cache == (14 if NORMAL_CACHE else 2)
        and prot & 4
        for _, kind, addr, size, cache, prot in s.transactions
        if kind == "read"
    )


def trap_setup() -> list[int]:
    """Return trap_program's setup: mtvec and the MMIO base in x1.

    With RVY the handler address and the MMIO base in x1 are made pointers
    (x31 is the scratch root), so mtvec and the reporting stores are
    authorised; without RVY the setup is the plain four instructions.
    """
    setup = [0x00000517, addi(10, 10, 0x100)] + rvy_pointer_instructions(31, (10,))
    return setup + [csr(0, 10, 0x305), 0x400000B7] + rvy_pointer_instructions(31, (1,))


def trap_program(
    s: System, body: list[int], *, trap_prefix: tuple[int, ...] = ()
) -> int:
    """Set mtvec and run optional handler instructions before reporting the trap CSRs.

    The setup is trap_setup(); the body follows it and its address is
    returned.
    """
    setup = trap_setup()
    tail = [addi(2, 0, 0xEE), store(2, 1, 8, 0), 0x0000006F]
    assert 4 * (len(setup) + len(body) + len(tail)) <= 0x100, "program overlaps handler"
    s.program(setup + body + tail)
    s.program(
        [
            *trap_prefix,
            csr(7, 0, 0x342, 2),
            store(7, 1, 0x10, 3),
            csr(8, 0, 0x341, 2),
            store(8, 1, 0x18, 3),
            csr(9, 0, 0x343, 2),
            store(9, 1, 0x20, 3),
            0x0000006F,
        ],
        s.boot + 0x100,
    )
    return s.boot + 4 * len(setup)


@cocotb.test()
async def misaligned_accesses_trap_before_mtvec_is_installed(dut: Any) -> None:
    """Reset mtvec=0 must not permit a misaligned load/store onto AXI."""
    for instruction, cause in ((load(3, 1, 1, 3), 4), (store(3, 1, 1, 3), 6)):
        s = System(dut)
        setup = [addi(1, 0, 0x58)] + pointers(1)
        s.program(setup + [instruction, 0x0000006F])
        s.program(
            [0x400000B7]
            + pointers(1)
            + [
                csr(7, 0, 0x342, 2),
                store(7, 1, 0x10, 3),
                csr(8, 0, 0x341, 2),
                store(8, 1, 0x18, 3),
                csr(9, 0, 0x343, 2),
                store(9, 1, 0x20, 3),
                0x0000006F,
            ],
            0,
        )
        await s.reset()
        await s.until_write(0x40000020)
        values = {addr: value for _, addr, value in s.effects}
        assert values[0x40000010] == cause
        assert values[0x40000018] == s.boot + 4 * len(setup)
        assert values[0x40000020] == 0x59
        assert not any(addr == 0x59 for _, _, addr, *_ in s.transactions)


def watch_errors(s: System, status: int) -> list[tuple[str, int]]:
    """Record accepted AXI errors and reject L0 fills in the single-read fault cases."""
    s.error_status = status
    errors: list[tuple[str, int]] = []
    d = s.dut

    def observe() -> None:
        if d.i_axi_rvalid.value and d.o_axi_rready.value and d.i_axi_rresp.value:
            errors.append(("R", int(d.i_axi_rresp.value)))
        if d.i_axi_bvalid.value and d.o_axi_bready.value and d.i_axi_bresp.value:
            errors.append(("B", int(d.i_axi_bresp.value)))
        if s.error_reads:
            assert not d.hart.cpu_inst.u_tomasulo.lq_l0_fill.value

    s.before_edge = observe
    return errors


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def device_read_error_is_precise_access_fault(dut: Any, status: int) -> None:
    """Check device read error is precise access fault."""
    s = System(dut)
    fault_pc = trap_program(s, [load(3, 1, 4, 4)])
    s.error_reads.add(0x40000004)
    await s.reset()
    errors = watch_errors(s, status)
    # mtval holds the load's virtual address.
    assert await s.until_write(0x40000020) == 0x40000004
    assert errors == [("R", status)]
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 5
    assert values[0x40000018] == fault_pc
    assert 0x40000008 not in values
    assert s.pops == 1


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def device_write_error_is_precise_access_fault(dut: Any, status: int) -> None:
    """Check device write error is precise access fault."""
    s = System(dut)
    fault_pc = trap_program(s, [store(0, 1, 0, 0)])
    s.error_writes.add(0x40000000)
    await s.reset()
    errors = watch_errors(s, status)
    assert await s.until_write(0x40000020) == 0x40000000
    assert errors == [("B", status)]
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 7
    assert values[0x40000018] == fault_pc
    assert 0x40000008 not in values
    assert sum(addr == 0x40000000 for _, addr, _ in s.effects) == 1


@cocotb.test(skip=NORMAL_CACHE)
async def uncached_amo_then_faulting_store(dut: Any) -> None:
    """Delay AMOADD.W's OKAY with an independent SD queued, then fail the SD."""
    s = System(dut)
    base, old, operand = 0x5000, 0x81234567, 0x35
    s.program([old], base)
    body = [
        0x00005237,  # lui x4, 5
        addi(6, 0, operand),
        enc_amoadd_w(5, 6, 4),
        store(6, 4, 8, 3),
    ]
    fault_pc = trap_program(s, body) + 4 * (len(body) - 1)
    # Replace the handler's final loop to report the committed AMO destination.
    s.program([store(5, 1, 0x28, 3), 0x0000006F], s.boot + 0x100 + 6 * 4)
    s.error_writes.add(base + 8)
    await s.reset()
    cpu = dut.hart.cpu_inst
    router = cpu.data_mem_request_router_inst
    sq = cpu.u_tomasulo.u_sq
    launches: list[tuple[int, int]] = []
    completions: list[tuple[int, int, int, int]] = []
    aw: list[int] = []
    w: list[int] = []
    eligible: list[int] = []

    def observe() -> None:
        if int(dut.o_axi_awvalid.value) and int(dut.i_axi_awready.value):
            aw.append(s.cycle)
        if int(dut.o_axi_wvalid.value) and int(dut.i_axi_wready.value):
            w.append(s.cycle)
        if int(router.o_uncached_write_byte_en.value):
            launches.append((s.cycle, int(router.o_data_mem_addr.value)))
        if int(sq.precommit_shared_ready.value) and int(
            sq.precise_launch_qualified.value
        ):
            eligible.append(s.cycle)
        if s.b and s.b[3] == base:
            assert int(sq.drain_entry_ready.value), (
                "younger SD was not ready behind AMO"
            )
        pulses = (
            int(router.o_amo_mem_write_done.value),
            int(router.o_amo_mem_write_error.value),
            int(router.o_sq_mem_write_done.value),
            int(router.o_sq_mem_write_error.value),
        )
        if any(pulses):
            assert len(s.completed_writes) == len(completions) + 1
            completions.append(pulses)

    s.before_edge = observe
    returned = 0xFFFFFFFF00000000 | old
    assert await s.until_write(0x40000028, timeout=3000) == returned
    assert [(a, v) for _, a, v in s.effects] == [
        (base, old + operand),
        (base + 8, operand),
        (0x40000010, 7),
        (0x40000018, fault_pc),
        (0x40000020, base + 8),
        (0x40000028, returned),
    ]
    assert [
        (a, size, cache)
        for _, op, a, size, cache, _ in s.transactions
        if op == "write" and a < s.device_base
    ] == [(base, 2, 2), (base + 8, 3, 2)]
    assert [a for _, a in launches] == [a for _, a, _ in s.effects]
    assert len(aw) == len(w) == len(launches)
    assert [a for _, a in s.completed_writes] == [a for _, a in launches[:-1]]
    first_b = s.completed_writes[0][0]
    assert max(aw[0], w[0]) + WRITE_RESPONSE_DELAY <= first_b
    assert eligible and first_b < eligible[0]
    # The SQ registers the precise launch before the router drives the write.
    assert launches[1][0] == eligible[0] + 1
    assert launches[1][0] <= min(aw[1], w[1])
    assert completions == [(1, 0, 0, 0), (0, 0, 1, 1)] + [(0, 0, 1, 0)] * 3
    dut._log.info(
        "AMO/SD launch=%s AW=%s W=%s B=%s done/error=%s",
        launches[:2],
        aw[:2],
        w[:2],
        s.completed_writes[:2],
        completions[:2],
    )


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def cached_read_error_reaches_the_pipeline(dut: Any, status: int) -> None:
    """Check cached read error reaches the pipeline."""
    s = System(dut)
    body = [
        0x80000237,
        (32 << 20) | (4 << 15) | (1 << 12) | (4 << 7) | 0x13,
        (32 << 20) | (4 << 15) | (5 << 12) | (4 << 7) | 0x13,
    ] + pointers(4)
    fault_pc = trap_program(s, body + [load(5, 4, 0, 3)]) + 4 * len(body)
    s.error_reads.add(0x80000000)
    await s.reset()
    errors = watch_errors(s, status)
    assert await s.until_write(0x40000020) == 0x80000000
    assert errors == [("R", status)]
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 5
    assert values[0x40000018] == fault_pc
    assert 0x40000008 not in values


@cocotb.test()
@cocotb.parametrize(status=[2, 3])
async def instruction_bus_error_is_instruction_access_fault(
    dut: Any, status: int
) -> None:
    """Check instruction bus error is instruction access fault."""
    s = System(dut)
    # Jump to another uncached block, after mtvec and the reporting base exist.
    target = s.boot + 0x200
    offset = target - (s.boot + 4 * len(trap_setup()))
    trap_program(
        s, [0x00000617, addi(12, 12, offset)] + pointers(12) + [(12 << 15) | 0x67]
    )
    s.error_reads.add(target)
    await s.reset()
    errors = watch_errors(s, status)
    assert await s.until_write(0x40000020) == target
    assert errors == [("R", status)]
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 1
    assert values[0x40000018] == target
    assert 0x40000008 not in values


async def fetch_retarget_trial(dut: Any, delay: int, trial: int) -> int:
    """Score a coincident response or return the timing correction in clocks."""
    b = TrapBench(dut)
    p = dut.hart.uncached_fetch
    front = b.cpu.if_stage_inst.pc_controller_inst
    # Give each reset a cold forward branch. Direction history can survive
    # reset and redirect fetch before the load supplying t1 returns.
    b.boot = 0x2000 + 0x100 * trial
    target = b.boot + 0x80
    b.setup += [addi(0, 0, 0)] * ((target - b.boot - 16) // 4 - len(b.setup))
    b.read_latency[DATA] = 40
    b.read_latency[target] = delay
    b.error_reads.add(target)
    ebreak = 0x00100073
    pc = await b.start(
        [
            load(6, 10, 0, 3),
            0x00031663,  # bne t1,zero,+12
            addi(5, 0, 1),
            addi(5, 0, 2),
            ebreak,
            0x6F,
        ]
    )
    # P uses slot 0 and AXI ID 34 for both 8-byte and 32-byte lines.
    assert pc + 16 == target and target % 64 == 0
    line_bytes = 32 if NORMAL_CACHE else 8
    tag_mask = (1 << (len(p.fill_line_q) // 2)) - 1
    reads: list[int] = []
    branch = retarget = error = retry = 0

    def observe() -> None:
        nonlocal branch, retarget, error, retry
        b.observe()
        if (
            dut.o_axi_arvalid.value
            and dut.i_axi_arready.value
            and int(dut.o_axi_araddr.value) == target
        ):
            assert int(dut.o_axi_arid.value) == 34 and int(dut.o_axi_arprot.value) & 4
            assert 1 << int(dut.o_axi_arsize.value) == line_bytes
            reads.append(b.cycle)
        if dut.i_axi_rvalid.value and dut.o_axi_rready.value and dut.i_axi_rresp.value:
            assert int(dut.i_axi_rresp.value) == 2 and int(dut.i_axi_rid.value) == 34
            assert len(reads) == 1 and b.cycle - reads[0] == delay
            b.error_reads.remove(target)
            b.read_latency.pop(target)
            dut._log.info("c%d AXI SLVERR id=34", b.cycle)
        if front.i_branch_taken.value:
            assert int(front.i_branch_target.value) == target and not branch
            assert len(reads) == 1 and reads[0] < b.cycle
            branch = b.cycle
        if p.i_retarget.value and int(p.i_pc.value) == target:
            assert branch and b.cycle == branch + 1, "missed branch recovery"
            retarget = b.cycle
        if not p.i_line_resp_valid.value:
            return
        slot = int(p.resp_slot.value)
        if p.i_line_resp_error.value:
            assert not error and not b.error_reads and slot == 0
            error = b.cycle
            if error == retarget:
                assert int(p.ask_q.value) == target and p.ask_pa_valid_q.value
                assert p.i_pa_valid.value and not (
                    p.i_fault0.value or p.ask_fault0_q.value
                )
                assert int(p.ask_pa0_q.value) == int(p.i_pa0.value) == target
                assert (
                    not dut.hart.provider_q.value and not dut.hart.fence_i_flush.value
                )
                assert int(p.fill_busy_q.value) & 1 and int(p.fill_sent_q.value) & 1
                assert not int(p.fill_discard_q.value) & 1
                assert int(p.fill_line_q.value) & tag_mask == target // line_bytes
                assert int(p.fill_error_owned.value) & 1
                invalidated = bool(p.invalidate.value)
                dut._log.info(
                    "c%d owned SLVERR slot=%d P=%#x invalidate=%d slot_valid=%d",
                    error,
                    slot,
                    target,
                    invalidated,
                    int(p.slot_valid_q.value) & 1,
                )
        elif len(reads) == 2 and slot == 0 and not retry:
            assert int(p.fill_line_q.value) & tag_mask == target // line_bytes
            assert int(p.i_line_resp_rdata.value) & 0xFFFFFFFF == ebreak
            retry = b.cycle
            dut._log.info("c%d retry returned EBREAK at %#x", retry, target)

    b.before_edge = observe
    await b.wait_for(
        lambda: bool(b.rob.head_valid.value) and int(b.rob.head_pc.value) == pc,
        "load supplying the branch",
    )
    assert int(b.file.satp.value) == 0 and int(b.cpu.csr_priv.value) == 3
    assert b.reg(10) == DATA and int(b.cpu.csr_mie.value) == 0
    b.arm()
    await b.wait_for(
        lambda: bool((error and retarget) or b.saved), "redirect and SLVERR"
    )
    assert not b.saved and error and retarget, "trap before response alignment"
    dut._log.info(
        "delay=%d first AR=%d branch=%d retarget=%d provider error=%d",
        delay,
        reads[0],
        branch,
        retarget,
        error,
    )
    if error != retarget:
        return retarget - error
    valid = int(p.slot_valid_q.value) & 1
    dut._log.info("slot after valid=%d error=%d", valid, int(p.slot_error_q.value) & 1)
    saved = await b.wait_for_save(error + 2048 - b.trigger)
    assert b.retired == [pc, pc + 4] and (b.reg(5), b.reg(6)) == (99, 41)
    assert not b.effects
    assert saved == ("m", (1, target, target), MTVEC)
    assert len(reads) == 1, f"repeated fetch of {target:#x} at cycles {reads}"
    return 0


@cocotb.test()
async def instruction_bus_error_on_same_pc_retarget(dut: Any) -> None:
    """Return one fetch SLVERR on the registered redirect to the same PC."""
    # Measure the provider delay with a late reply, start one clock early,
    # then adjust by one clock per fresh trial until both edges coincide.
    delay = 128
    for trial in range(16):
        assert 1 <= delay <= 256, "redirect outside the response delay range"
        delta = await fetch_retarget_trial(dut, delay, trial)
        if not delta:
            return
        delay += delta - 1 if trial == 0 else (1 if delta > 0 else -1)
    raise AssertionError("no owned fetch error on the retarget edge in 16 trials")


@cocotb.test()
async def decerr_load_with_simultaneous_writeback_okay(dut: Any) -> None:
    """Accept a load DECERR and an unrelated dirty victim's OKAY on one edge."""
    s = System(dut)
    ddr = 0x8000_0000
    size, ways = int(dut.L2_CACHE_BYTES.value), int(dut.L2_WAYS.value)
    # Dirty one more line than fits in a set to get a real writeback owner.
    body = [0x00109213, 0x000052B7, addi(6, 0, 0x321)]  # x4 = 2*x1, x5 = 0x5000
    previous = ddr
    for n in range(ways + 1):
        address = l2_alias(ddr, ddr + n * (size // ways), size, ways)
        assert 0 <= address - previous < 2048
        body += [addi(4, 4, address - previous), store(6, 4, 0, 3)]
        previous = address
    body += [0x0FF0000F, load(7, 5, 0, 3)]
    pc = trap_program(s, body) + 4 * (len(body) - 1)
    s.error_reads.add(0x5000)
    s.error_status = 3
    await s.reset()
    for _ in range(3000):
        await s.step()
        # Either request can arrive first. Keep it queued until both are ready.
        read = next((r for r in s.reads if r[1] == 32), None)
        if read and s.replies:
            _, bid, status, victim = s.replies[0]
            assert bid < 32 and victim >= ddr and not status
            s.replies[0] = (s.cycle + 1, bid, status, victim)
            s.reads[s.reads.index(read)] = (s.cycle + 1, *read[1:])
            break
        if read:
            s.reads[s.reads.index(read)] = (s.cycle + 2, *read[1:])
        if s.replies:
            s.replies[0] = (s.cycle + 2, *s.replies[0][1:])
    else:
        raise AssertionError(
            ("missing simultaneous writeback and load owners", s.transactions)
        )

    accepted: list[int] = []

    def observe() -> None:
        if (
            dut.i_axi_rvalid.value
            and dut.o_axi_rready.value
            and int(dut.i_axi_rid.value) == 32
        ):
            assert int(dut.i_axi_rresp.value) == 3
            assert dut.i_axi_bvalid.value and dut.o_axi_bready.value
            assert int(dut.i_axi_bid.value) == bid and not dut.i_axi_bresp.value
            accepted.append(s.cycle)

    s.before_edge = observe
    assert await s.until_write(0x40000020) == 0x5000
    assert accepted == [cycle for cycle, addr in s.completed_writes if addr == victim]
    assert len(accepted) == 1
    dut._log.info("Cycle %d accepted DECERR R ID 32 and OKAY B ID %d", accepted[0], bid)
    assert not dut.cluster_memory.gen_coherent_tier.home.wb_valid_q.value
    values = {addr: value for _, addr, value in s.effects}
    assert values[victim] == 0x321
    assert values[0x40000010] == 5 and values[0x40000018] == pc
    assert 0x40000008 not in values


@cocotb.test()
async def interrupt_waits_for_side_effecting_read_to_retire(dut: Any) -> None:
    """Check interrupt waits for side effecting read to retire."""
    s = System(dut)
    trap_program(
        s,
        [
            addi(2, 0, 8),
            csr(0, 2, 0x304),
            csr(0, 2, 0x300),
            load(3, 1, 4, 4),
            0x0000006F,
        ],
    )
    s.program(
        [csr(7, 0, 0x342, 2), store(7, 1, 0x10, 3), store(3, 1, 0x28, 0), 0x0000006F],
        s.boot + 0x100,
    )
    await s.reset()
    for _ in range(5000):
        await s.step()
        if s.pops:
            break
    else:
        raise AssertionError("device read did not start")
    # The device has been consumed but its R response is still outstanding.
    dut.i_interrupts.value = 1  # MSIP
    assert await s.until_write(0x40000028) == 0xA5
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == (1 << 63) | 3
    assert s.pops == 1


@cocotb.test()
async def interrupt_waits_for_device_store_response(dut: Any) -> None:
    """Check that an IRQ waits for B and does not replay a completed side effect."""
    s = System(dut)
    first_body_pc = trap_program(
        s,
        [
            addi(2, 0, 8),
            csr(0, 2, 0x304),
            csr(0, 2, 0x300),
            store(2, 1, 0, 0),
            0x0000006F,
        ],
    )
    await s.reset()
    assert await s.until_write(0x40000000) == 8
    assert not s.completed_writes
    dut.i_interrupts.value = 1  # MSIP while B is still outstanding.
    await s.until_write(0x40000020)
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == (1 << 63) | 3
    assert values[0x40000018] == first_body_pc + 16
    assert sum(addr == 0x40000000 for _, addr, _ in s.effects) == 1
    first_b = next(cycle for cycle, addr in s.completed_writes if addr == 0x40000000)
    handler_write = next(cycle for cycle, addr, _ in s.effects if addr == 0x40000010)
    assert handler_write > first_b


async def reset_mid_read(dut: Any, reset_cycles: int) -> None:
    """Reset with an old-epoch read in flight; check the drain and the new boot."""
    s = System(dut)
    s.program([0x400000B7] + pointers(1) + [load(3, 1, 4, 4), 0x0000006F])
    s.program(
        [0x400000B7]
        + pointers(1)
        + [
            addi(3, 0, 0x42),
            store(3, 1, 0x10, 0),
            addi(2, 0, 0x77),
            store(2, 1, 8, 0),
            0x0000006F,
        ],
        0x1800,
    )
    await s.reset()
    for _ in range(5000):
        await s.step()
        if s.pops:
            break
    else:
        raise AssertionError("old-epoch read did not start")
    dut.i_rst.value = 1
    dut.i_boot_addr.value = 0x1800
    for _ in range(reset_cycles):
        await s.step()
    dut.i_rst.value = 0
    assert await s.until_write(0x40000008) == 0x77
    assert s.pops == 1
    assert next(value for _, addr, value in s.effects if addr == 0x40000010) == 0x42


@cocotb.test()
async def core_reset_drains_old_epoch_and_samples_new_boot(dut: Any) -> None:
    """Check core reset drains old epoch and samples new boot."""
    await reset_mid_read(dut, 3)


@cocotb.test()
async def single_cycle_reset_drains_old_epoch_and_samples_new_boot(dut: Any) -> None:
    """One reset cycle does the same."""
    await reset_mid_read(dut, 1)


@cocotb.test()
async def buffered_store_refill_error_stops_retirement(dut: Any) -> None:
    """Check buffered store refill error stops retirement."""
    s = System(dut)
    s.allow_fatal = True
    s.program(
        [
            0x400000B7,
            0x80000237,
            (32 << 20) | (4 << 15) | (1 << 12) | (4 << 7) | 0x13,
            (32 << 20) | (4 << 15) | (5 << 12) | (4 << 7) | 0x13,
        ]
        + pointers(1, 4)
        + [
            store(0, 4, 0, 3),
            0x0FF0000F,
            addi(2, 0, 1),
            store(2, 1, 8, 0),
            0x0000006F,
        ]
    )
    s.error_reads.add(0x80000000)
    await s.reset()
    for _ in range(5000):
        await s.step()
        if int(dut.o_fatal_error.value):
            break
    else:
        raise AssertionError("buffered store failure did not assert fatal")
    assert int(dut.o_fatal_addr.value) == 0x80000000
    effects_after_drain = None
    for cycle in range(50):
        await s.step()
        assert int(dut.o_fatal_error.value)
        if cycle > 3:
            assert not int(dut.o_commit_valid.value)
        # Requests accepted before the asynchronous failure remain obligations.
        # Once those channels drain, no later CPU side effect may appear.
        if cycle == 20:
            effects_after_drain = len(s.effects)
        elif cycle > 20:
            assert len(s.effects) == effects_after_drain


def _jal_x0(offset: int) -> int:
    """Encode a JAL x0 relative jump."""
    assert -1048576 <= offset < 1048576 and offset % 2 == 0
    imm = offset & 0x1FFFFF
    return (
        (((imm >> 20) & 0x1) << 31)
        | (((imm >> 1) & 0x3FF) << 21)
        | (((imm >> 11) & 0x1) << 20)
        | (((imm >> 12) & 0xFF) << 12)
        | 0x6F
    )


@cocotb.test()
async def buffered_store_refill_error_holds_queued_dispatch(dut: Any) -> None:
    """Hold dispatch on fatal stop while ALU bundles stream from the queue."""
    # Two initial bundle phases keep at least one run on an ALU pair when the
    # fatal stop registers, even if refill latency shifts by a cycle.
    for pad in (0, 2):
        s = System(dut)
        s.allow_fatal = True
        loop = [addi(7, 7, 1), addi(8, 8, 1)] * 4
        s.program(
            [
                0x80000237,
                (32 << 20) | (4 << 15) | (1 << 12) | (4 << 7) | 0x13,
                (32 << 20) | (4 << 15) | (5 << 12) | (4 << 7) | 0x13,
                store(0, 4, 0, 3),
            ]
            + [addi(9, 9, 1)] * pad
            + loop
            + [_jal_x0(-4 * len(loop))]
        )
        s.error_reads.add(0x80000000)
        await s.reset()
        for _ in range(5000):
            await s.step()
            if int(dut.o_fatal_error.value):
                break
        else:
            raise AssertionError("buffered store failure did not assert fatal")
        assert int(dut.o_fatal_addr.value) == 0x80000000
        for cycle in range(50):
            await s.step()
            assert int(dut.o_fatal_error.value)
            if cycle > 3:
                assert not int(dut.o_commit_valid.value)
                assert not int(dut.o_debug_commit_valid.value)


@cocotb.test()
async def uncached_byte_lanes_and_retained_memory_after_reset(dut: Any) -> None:
    """Exercise every aligned byte/halfword/word/dword lane across two boots."""
    memory = {0x5000 + n: 0xA0 + n for n in range(8)}
    device_value = 0xE1D2C3B4A5968778
    for n in range(8):
        memory[0x40000600 + n] = (device_value >> (8 * n)) & 255
        memory[0x5100 + n] = (device_value >> (8 * n)) & 255

    for pattern in (0xFEDCBA9876543210, 0x0123456789ABCDEF):
        # Fabric reset discards old responses; external RAM retains its bytes.
        s = System(dut)
        s.memory = memory
        for n in range(8):
            memory[0x6000 + n] = (pattern >> (8 * n)) & 255
        code = [0x400000B7, 0x00005237, 0x000062B7] + pointers(1, 4, 5)
        code += [load(2, 5, 0, 3)]
        expected = {}
        expected_accesses = []
        report_offset = 0x100
        ram = bytearray(memory[0x5000 + n] for n in range(8))
        for size in range(4):
            width = 1 << size
            load_kind = size + 4 if size < 3 else 3
            for offset in range(0, 8, width):
                code += [
                    store(2, 4, offset, size),
                    load(3, 4, offset, load_kind),
                    store(3, 1, report_offset, 3),
                    load(3, 4, 0, 3),
                    store(3, 1, report_offset + 8, 3),
                ]
                expected_accesses += [
                    ("write", 0x5000 + offset, size, 2),
                    ("read", 0x5000 + offset, size, 2),
                    ("read", 0x5000, 3, 2),
                ]
                ram[offset : offset + width] = pattern.to_bytes(8, "little")[:width]
                expected[0x40000000 + report_offset] = pattern & (
                    (1 << (8 * width)) - 1
                )
                expected[0x40000000 + report_offset + 8] = int.from_bytes(ram, "little")
                report_offset += 16
        # Independent Normal reads cannot forward from the stores above.
        # The strict profile issues each narrow access; the read-cache profile
        # fills one aligned dword and may serve subsequent lanes from L0.
        for size in range(4):
            width = 1 << size
            load_kind = size + 4 if size < 3 else 3
            for offset in range(0, 8, width):
                code += [
                    load(3, 4, 0x100 + offset, load_kind),
                    store(3, 1, report_offset, 3),
                ]
                expected_accesses.append(("read", 0x5100 + offset, size, 2))
                expected[0x40000000 + report_offset] = (
                    device_value >> (8 * offset)
                ) & ((1 << (8 * width)) - 1)
                report_offset += 8
        for size in range(4):
            width = 1 << size
            load_kind = size + 4 if size < 3 else 3
            for offset in range(0, 8, width):
                # This model's device register is read-only; writes are
                # observed as transactions without changing the read value.
                code += [
                    load(3, 1, 0x600 + offset, load_kind),
                    store(3, 1, report_offset, 3),
                    store(2, 1, 0x600 + offset, size),
                ]
                expected_accesses += [
                    ("read", 0x40000600 + offset, size, 0),
                    ("write", 0x40000600 + offset, size, 0),
                ]
                expected[0x40000000 + report_offset] = (
                    device_value >> (8 * offset)
                ) & ((1 << (8 * width)) - 1)
                report_offset += 8
        code += [addi(6, 0, 1), store(6, 1, 8, 0), 0x0000006F]
        s.program(code)
        await s.reset()
        assert await s.until_write(0x40000008) == 1
        observed = {addr: value for _, addr, value in s.effects if addr in expected}
        assert observed == expected
        assert bytes(memory[0x5000 + n] for n in range(8)) == ram
        observed_accesses = [
            (kind, addr, size, cache)
            for _, kind, addr, size, cache, _ in s.transactions
            if (
                0x5000 <= addr < 0x5008
                or 0x5100 <= addr < 0x5108
                or 0x40000600 <= addr < 0x40000608
            )
        ]
        if NORMAL_CACHE:
            expected_accesses = [
                (kind, addr & ~7, 3, 14)
                if kind == "read" and cache == 2
                else (kind, addr, size, 6)
                if kind == "write" and cache == 2
                else (kind, addr, size, cache)
                for kind, addr, size, cache in expected_accesses
            ]
        observed_counts = Counter(observed_accesses)
        expected_counts = Counter(expected_accesses)
        assert not observed_counts - expected_counts
        for access, count in expected_counts.items():
            kind, addr, _, cache = access
            # A dependent Normal load may forward from the store queue.
            # Device reads and the independent Normal reads must reach AXI.
            if (
                kind == "write"
                or cache == 0
                or (not NORMAL_CACHE and 0x5100 <= addr < 0x5108)
            ):
                assert observed_counts[access] == count, access
        if NORMAL_CACHE:
            assert observed_counts[("read", 0x5100, 3, 14)] >= 1


class _FenceInversionError(Exception):
    """The peer and hart completed a pair forbidden by the selected fence."""


async def _strict_order(
    dut: Any, kind: str, name: str, fence: int, selected: bool = True
) -> None:
    """Order the independent peer immediately after the designated rising edges."""
    pointer, data = 0x81000000, 0x20100
    flag = 0x40000030 if kind in ("input", "output") else 0x20000
    writing = kind in ("store", "output")
    inversions: list[str] = []
    for delay in DELAYS:
        for offset in (0, 8, 32, 96):
            s = System(dut, boot=0x82000000)
            put(s, pointer, flag)
            put(s, data, 0)
            put(s, flag, 0)
            if kind == "output":
                s.device_registers.add(flag)
            # Keep all four measured instructions within one DDR fetch line.
            pc = s.boot + 0x80
            setup = [
                0x081005B7,
                0x00459593,  # a1 = P
                0x00020637,
                addi(12, 12, 256),  # a2 = D
                (flag & ~4095) | (13 << 7) | 0x37,
                addi(13, 13, flag & 4095),
                addi(14, 0, 1),
            ]
            if name == "i,i":
                # No PMP on this core. Run S-mode Bare with menvcfg.FIOM set.
                setup += [
                    csr(0, 14, 0x30A, 2),
                    0x00B71113,
                    csr(0, 2, 0x300),
                    0x197,
                    addi(3, 3, pc - s.boot - 4 * (len(setup) + 3)),
                    csr(0, 3, 0x341),
                    0x30200073,
                ]
            else:
                setup += [_jal_x0(pc - s.boot - 4 * len(setup))]
            s.program(setup)
            older = store(14, 13, 0, 3) if writing else load(5, 10, 0, 3)
            s.program([load(10, 11, 0, 3), older, fence, load(6, 12, 0, 3), SPIN], pc)
            await s.reset()
            t = Trace(s, delay)
            # R for P is due just after both peer operations. Other IDs
            # keep their own deadlines, even while this one is parked.
            s.read_delay = lambda addr: offset + 2 if addr == pointer else 1 + delay
            ready: int | None = None
            store_ready = False
            snapshots: list[tuple[int, int, int, int, int]] = []

            def observe() -> None:
                nonlocal ready, store_ready
                lq = t.lq
                if (
                    int(lq.lq_addr_update_we.value)
                    and int(t.wrapper.lq_effective_addr.value) == data
                ):
                    ready = s.cycle
                if writing:
                    valid, addr_ok, data_ok = signals(
                        t.sq, "sq_valid sq_addr_valid sq_data_valid"
                    )
                    store_ready |= bool(valid & addr_ok & data_ok) and not any(
                        c.pc == pc for c in t.commits
                    )
                else:
                    assert not int(t.sq.sq_valid.value)
                if int(lq.fast_resp_now.value):
                    addr, tag, val, drop = signals(
                        lq,
                        "fast_addr fast_rob_tag i_mem_read_data drop_mem_response_now",
                    )
                    snapshots.append((s.cycle, addr, tag, val, drop))
                if int(dut.o_axi_arvalid.value) and int(dut.i_axi_arready.value):
                    addr, ident, size = signals(
                        dut, "o_axi_araddr o_axi_arid o_axi_arsize"
                    )
                    if addr in (flag, data):
                        assert (ident, size) == (32, 3)
                    if addr == pointer:
                        assert ident < 32

            t.monitor = observe
            while pointer not in t.pending.values():
                await t.tick(t.start + 65536, "pointer AR")
            ar = s.cycle
            if name == "i,i":
                assert int(t.cpu.csr_priv.value) == 1 and int(
                    t.cpu.csr_file_inst.menvcfg_fiom.value
                )
            for _ in range(offset):
                await t.tick(ar + offset + 64, "peer start")
            assert pointer in t.pending.values()
            put(s, data, 1)
            t.log("peer D=1")
            await t.tick(ar + offset + 64, "peer flag")
            assert pointer in t.pending.values(), t.dump("missed peer window")
            peer = None
            if writing:
                peer = word(s, flag)
                t.log(f"peer X={peer}")
            else:
                put(s, flag, 1)
                t.log("peer F=1")
            release = s.cycle
            while not any(c.pc == pc + 12 for c in t.commits) or (
                writing and not s.completed_writes
            ):
                await t.tick(release + 4096, "retire and drain")
            sequence = [c for c in t.commits if pc <= c.pc <= pc + 12]
            assert [c.pc for c in sequence] == [pc + i * 4 for i in range(4)]
            assert sequence[0].value == flag and sequence[3].rd == 6
            if writing:
                assert [(a, v) for _, a, v in s.effects] == [
                    (flag, 1)
                ] and s.completed_writes[0][1] == flag
                # The Device register latches its bus value on the AW/W pair.
                assert word(s, flag) == 1 and peer in (0, 1) and store_ready
            else:
                assert sequence[1].rd == 5 and sequence[1].value == 1
            old = sequence[3].value == 0 and (not writing or peer == 0)
            assert sequence[3].value in (0, 1)
            assert any(addr == data and not drop for _, addr, _, _, drop in snapshots)
            assert ready is not None and ready < sequence[0].cycle, t.dump(
                "D ready too late"
            )
            label = f"{kind} {name} delay={delay} offset={offset}"
            dut._log.info(
                "%s F/X=%#x D=%#x initially 0 P=%#x AR=%d D_ready=%s fast(cycle,addr,tag,value,drop)=%s inversion=%s %s",
                label,
                flag,
                data,
                pointer,
                ar,
                ready,
                snapshots,
                old,
                list(t.events),
            )
            if selected and old:
                inversions.append(label)
    if inversions:
        raise _FenceInversionError(
            f"{len(inversions)} forbidden retirements, first {inversions[0]}"
        )


@cocotb.test(skip=NORMAL_CACHE)
@cocotb.parametrize(name=["r,r", "tso", "i,i"])
async def fence3_strict_normal_mp(dut: Any, name: str) -> None:
    """Observe a peer publishing Normal data then a Normal flag."""
    fences = {"r,r": 0x0220000F, "tso": 0x8330000F, "i,i": 0x0880000F}
    await _strict_order(dut, "load", name, fences[name])


@cocotb.test(skip=NORMAL_CACHE)
async def fence3_strict_normal_input(dut: Any) -> None:
    """Read a Device flag that follows publication of Normal data."""
    await _strict_order(dut, "input", "i,r", 0x0820000F)


@cocotb.test(skip=NORMAL_CACHE)
@cocotb.parametrize(kind=["store", "output"])
async def fence3_strict_normal_sb(dut: Any, kind: str) -> None:
    """Order a ready Normal or Device store against the peer's data write."""
    name, mask = ("w,r", 0x0120000F) if kind == "store" else ("o,r", 0x0420000F)
    await _strict_order(dut, kind, name, mask)


@cocotb.test(skip=NORMAL_CACHE)
async def strict_normal_unordered_controls(dut: Any) -> None:
    """Allow either observation with an empty predecessor mask or NOP."""
    for kind in ("load", "input", "store", "output"):
        await _strict_order(dut, kind, "0,r", 0x0020000F, False)
        await _strict_order(dut, kind, "nop", NOP, False)


async def _private_trial(
    dut: Any,
    addr: int,
    size: int,
    form: str,
    order: tuple[int, int],
    pressure: bool,
    delays: tuple[int, int, int],
    align: int = 0,
) -> tuple[bool, bool]:
    """Check precise SC completion in private RAM with independent AXI delays."""
    from cocotb_tests.integration.lrsc_progress import Loop, sector

    # Use distinct branch PCs for the two widths and regions. Prediction
    # history at a reused PC can survive a short bench reset.
    region = int(addr == 0x30000)
    slot = (region * 2 + size - 2) * 2 + int(not pressure)
    s = System(dut, boot=0x82000000 + slot * 64)
    stub = s.boot + 0x200 if form == "forward" else None
    loop = Loop(s, addr, size, form, order, s.boot + 0x138, stub)
    # AUIPC points the fall-through load into a separate cold DDR line.
    setup = [0x01000597, addr | 0x537]
    start = s.boot
    if stub:
        assert loop.forward is not None
        # Run the same branch untaken before changing t2 for the taken pass.
        setup += [addi(7, 0, 0), addi(12, 0, 1)]
        s.program(setup + [_jal_x0(loop.forward - start - 4 * len(setup))])
        setup = [addi(12, 0, 0)]
        start = stub
    setup += [addi(7, 0, 1)]
    stores = [128, 160, 192, 224] if pressure else []
    if pressure:
        # Independent replies compete for the shared LQ response port.
        setup += [load(15, 11, 64, 3), load(16, 10, 64, 3)]
        setup += [store(7, 10, offset, 3) for offset in stores]
    s.program(setup + [_jal_x0(loop.lr - start - 4 * len(setup))], start)
    await s.reset()
    await s.start_with_memory()
    ar, read, b = delays
    t = Trace(s, read)
    loop.attach(t)
    s.ar_stalls = ar
    s.read_delay = lambda a: 1 + read + (align if a == addr + 64 else 0)
    s.write_latency = 1 + b
    r, sq = t.cpu.data_mem_request_router_inst, t.sq
    launches: list[tuple[int, int, int]] = []
    firing: list[tuple[int, int]] = []
    replies: list[tuple[int, int]] = []
    completions: list[tuple[int, int, int]] = []
    phases: list[tuple[int, ...]] = []
    busy = held = False

    def observe() -> None:
        nonlocal busy, held
        n = s.cycle
        live, parked, address, cached_hold, writing, uncached, cached = signals(
            r,
            "lq_live_read_accepted lq_pending_read_accepted o_data_mem_addr o_cached_read_held i_uncached_write_inflight i_uncached_read_valid i_cached_read_valid",
        )
        if (live or parked) and address == addr:
            launches.append((n, live, parked))
        busy |= bool(writing and not loop.loads)
        held |= bool(cached_hold)
        shield = int(t.cpu.device_read_shield_q.value)
        arm, permit, tag, fire, ready = signals(
            sq,
            "uncached_armed_q uncached_sc_permit_q uncached_sc_tag_q mem_write_precommit_fire_next i_uncached_store_result_ready",
        )
        head = int(t.cpu.head_tag.value)
        if fire and permit:
            assert shield and arm and tag == head
            firing.append((n, tag))
        if s.b and int(dut.o_axi_bready.value) and s.b[3] == addr:
            _, ident, status, _ = s.b
            assert ident == 32 and status == 0
            replies.append((n, status))
        # fu_complete_t starts with valid and the ROB tag. The SQ keeps
        # this packet live until the MEM result adapter accepts it.
        packet = sq.o_uncached_store_complete
        bits = len(t.cpu.head_tag)
        top = int(packet.value) >> (len(packet) - 1 - bits)
        if top >> bits:
            complete_tag = top & ((1 << bits) - 1)
            completions.append((n, complete_tag, ready))
            if ready:
                assert int(t.wrapper.mem_source_live.value) & 4
        state = (
            writing,
            uncached,
            cached,
            cached_hold,
            shield,
            arm,
            permit,
            tag if permit else -1,
            fire,
        )
        if not phases or phases[-1][1:] != state:
            phases.append((n, *state))
        t.history[-1] += (
            f" write/uc/cached/hold/shield/arm/permit/tag/fire={state} packet={top} ready={ready}"
        )

    loop.extra = observe
    # Include all setup and fetch service in the bound. No retry restarts it.
    while not loop.winner:
        await t.tick(t.start + 32768, "private SC retirement")
    win = loop.winner
    while not loop.exited:
        await t.tick(win.cycle + 1024, "private loop exit")
    for _ in range(32):
        await t.tick(win.cycle + 4096, "private write tail")
    dut._log.info(
        "private addr=%#x initial=%064x cache=%s size=%d form=%s order=%s pressure=%s "
        "AR/R/B=%s align=%d start=%d image=%s read(live,parked)=%s "
        "write/uc/cached/hold/shield/arm/permit/tag/fire=%s precommit=%s B=%s SQ(tag,ready)=%s "
        "winner=%s recovery=%s held=%s effects=%s masks=%s pre-edge=%s",
        addr,
        sector(addr, size, 8),
        NORMAL_CACHE,
        size,
        form,
        order,
        pressure,
        delays,
        align,
        t.start,
        [hex(i) for i in loop.image],
        launches,
        phases,
        firing,
        replies,
        completions,
        win,
        t.recovery,
        held,
        s.effects,
        s.write_masks,
        list(t.events),
    )
    assert launches and all(lr.value == 8 for lr in loop.loads)
    assert [(a, value) for _, a, value in s.effects] == [
        (addr + offset, 1) for offset in stores
    ] + [(addr, 9)]
    assert s.write_masks[-1] == (1 << (1 << size)) - 1
    assert word(s, addr, 32) == sector(addr, size, 9)
    assert len(replies) == len(firing) == 1 and firing[0][1] == win.tag
    assert firing[0][0] < s.effects[-1][0] < replies[0][0] < win.cycle
    accepted = [n for n, tag, ready in completions if ready and tag == win.tag]
    assert len(accepted) == 1 and replies[0][0] < accepted[0] < win.cycle
    assert not pressure or busy
    recovered = False
    if loop.forward:
        visits = [c.cycle for c in t.commits if c.pc == loop.forward]
        assert len(visits) >= 2
        recovered = any(
            visits[0] < n <= visits[1] and pc == loop.forward and n < firing[0][0]
            for n, pc in t.recovery
        )
        assert any(c.pc == loop.forward + 4 and c.cycle < visits[1] for c in t.commits)
        assert not any(
            c.pc == loop.forward + 4 and c.cycle >= visits[1] for c in t.commits
        )
    return held, recovered


async def _private_progress(dut: Any) -> None:
    """Cover both X3 private ranges, varying AR, R and B independently."""
    from itertools import product
    from cocotb_tests.integration.lrsc_progress import FORMS, ORDERS

    for addr in (0x10000, 0x30000):
        held = False
        # Offset the independent setup read to put its reply on the same
        # cycle as the older cold DDR response. An early load miss can
        # beat the instruction fetch to DDR, moving the reply earlier.
        for align in range(6 + TAG_TABLE_LATENCY, 16 + TAG_TABLE_LATENCY):
            overlap, _ = await _private_trial(
                dut, addr, 2, "short", ORDERS[0], True, (0, 0, 0), align
            )
            held |= overlap
        assert held
        for size in (2, 3):
            recovery = False
            for i, (ar, read, b) in enumerate(product(DELAYS, repeat=3)):
                for pressure in (True, False):
                    _, recovered = await _private_trial(
                        dut,
                        addr,
                        size,
                        FORMS[i % 4],
                        ORDERS[(i + i // 3) % 3],
                        pressure,
                        (ar, read, b),
                    )
                    recovery |= pressure and recovered
            assert recovery, (addr, size)


@cocotb.test(skip=NORMAL_CACHE)
async def lrsc_private_bram_retry(dut: Any) -> None:
    """Check private LR/SC through the strict Normal adapter."""
    await _private_progress(dut)


# AXI load response delays in clocks. Use separate PCs for each case and hold
# both direction predictors low so prior training or random-start tables cannot
# steer the conditional branches in PD.
_PD_DELAYS = {
    "early_edge": 10,
    "early_next": 11,
    "early_stall": 32,
    "early_target": 32,
    "commit_edge": 49,
    "commit_next": 50,
    "commit_stall": 55,
    "commit_target": 65,
    "control": 10,
}


@cocotb.test(skip=NORMAL_CACHE)
@cocotb.parametrize(case=list(_PD_DELAYS))
async def pd_redirect_vs_older_recovery_progress(dut: Any, case: str) -> None:
    """Check PC selection and retirement when an older redirect meets a backing call."""
    from encoders.instruction_encode import enc_b, enc_i, enc_i_jalr, enc_j, enc_lui
    from cocotb_tests.if_stage.test_if_stage import _fast_btb_rows

    commit = case.startswith("commit")
    stall = case.endswith("stall")
    control = case == "control"
    index = list(_PD_DELAYS).index(case)
    site = 0x1200 + index * 0x80
    call = site + 4
    target = 0x3000 + index * 0x20
    good = site + 0x600
    entry = site - (24 if commit else 16)
    branch = entry + 8
    s = System(dut, boot=call)
    cpu = dut.hart.cpu_inst
    front = cpu.if_stage_inst
    # Train the backing BTB after initialization. A taken conditional branch in
    # the call's fast-BTB set then evicts the call from the fast BTB only:
    # conditional branches do not train the backing BTB.
    # On the second visit an unpredicted JALR can hold the call in PD while
    # the older branch still waits for the load.
    evict = call + 8 * _fast_btb_rows(front)
    s.read_latency[site] = 520
    s.program(
        [
            enc_i_jalr(0, 5, 0) if stall else addi(7, 0, 7),
            enc_j(1, target - call),
            0x13,
            0x13,
        ],
        site,
    )
    s.program(
        [
            0x13,
            enc_lui(4, 0x40000),
            enc_i(1, 4, 1, 4),
            addi(10, 0, 1),
            enc_j(0, evict - (target + 16)),
        ],
        target,
    )
    s.program([enc_b(0, 0, 0, entry - evict)], evict)
    s.read_latency[0x80000040] = _PD_DELAYS[case] - TAG_TABLE_LATENCY
    # BEQ redirects early. For commit recovery, a slow load holds the ROB head
    # while a younger cold JAL redirects to site - 8 during the older BEQ's
    # resolution window, suppressing early recovery for the BEQ so it recovers
    # at commit once the load retires.
    if commit:
        # mul s0, x0, x0 (four clocks with MUL_LOW_EARLY) schedules BEQ resolution against a
        # younger cold JAL (fetched in the same 8-byte word) that activates
        # early recovery to site - 8 on D+2 (blocking issue) and flushes the
        # backend on D+3 (where the surviving BEQ updates the ROB while early
        # relaunch is blocked), so BEQ recovers at commit once the slow load
        # into x5 retires. Two BNEs at site - 8 and site - 4 run sequentially
        # into site (and keep the stall-case JALR behind them once x5 completes).
        body = [
            load(5, 4, 64, 3),
            0x02000433,
            enc_b(0, 8, 0, good - branch),
            enc_j(0, (site - 8) - (branch + 4)),
            enc_b(0, 5, 1, 16),
            enc_b(0, 5, 1, 16),
        ]
    else:
        body = [
            0x13,
            load(5, 4, 64, 3),
            enc_b(0, 5, int(control), good - branch),
            0x13,
        ]
    s.program(body, entry)
    s.program([addi(11, 11, 1)] * 10, good)
    expected = [entry, entry + 4, branch]
    if control:
        expected += [branch + 4, site, call, target, target + 4]
    else:
        expected += list(range(good, good + 24, 4))

    await s.reset()
    await s.start_with_memory()
    pc = front.pc_controller_inst
    pd = cpu.pd_stage_inst
    dut.i_disable_branch_prediction.value = 1
    # In a close collision only the sequential fetch has left IF. Also
    # exercise a later recovery after an actual call-target read has issued.
    delayed = target if case.endswith("target") else site + 8
    delayed_id = None
    request = reply = release = recovery = held = marker = 0
    waited = jal_early_to_site = False
    retired: list[int] = []
    next_pc = None
    try:
        # i_disable_branch_prediction leaves bimodal and tagged direction
        # predictions active in PD; force both low for the conditional branches.
        front.dir_taken_f0.value = Force(0)
        front.f1_tage_cov.value = Force(0)
        for _ in range(1200):
            await s.step()
            if s.accepted_read:
                addr, ident = s.accepted_read
                if addr == site:
                    if site in s.read_latency:
                        del s.read_latency[site]
                    else:
                        dut.i_disable_branch_prediction.value = 0
                        s.read_latency[delayed] = 48
                if addr == delayed and delayed in s.read_latency:
                    assert not request
                    request, delayed_id = s.cycle, ident
            # step clears the pending response only on an R handshake.
            if (
                request
                and not reply
                and dut.i_axi_rvalid.value
                and s.r is None
                and int(dut.i_axi_rid.value) == delayed_id
            ):
                reply = s.cycle
            if (
                cpu.dbg_rs_dispatch_valid.value
                and int(cpu.dbg_rs_dispatch_pc.value) == branch
            ):
                waited = not cpu.dbg_rs_dispatch_src1_ready.value
            pcs = s.committed_pcs()
            if good in pcs:
                marker = s.cycle
            if retired or entry in pcs:
                retired.extend(pcs)
            if not waited:
                continue
            if (
                commit
                and cpu.early_mispredict_active.value
                and int(cpu.early_mispredict_pc.value) == branch + 4
                and cpu.early_mispredict_is_jal.value
            ):
                jal_early_to_site = True
            if next_pc is not None:
                assert int(pc.pc_q.value) == next_pc
                next_pc = None
            assert not cpu.trap_save_m.value
            if cpu.pd_redirect.value:
                assert not release, "PD replayed the call"
                assert (
                    pd.o_pd_backing_refresh.value
                    and int(pd.o_pd_backing_refresh_pc.value) == call
                )
                assert (
                    cpu.pd_redirect_ras_push.value
                    and bool(cpu.pd_redirect_slot2.value) != stall
                )
                assert int(pc.i_pd_redirect_target.value) == target
                if cpu.dbg_pipeline_stall.value:
                    assert not pc.i_pd_redirect.value
                    held += 1
                else:
                    assert pc.i_pd_redirect.value
                    release = s.cycle
            elif held and not release:
                raise AssertionError("PD lost the held call")
            if pc.i_branch_taken.value:
                if commit and int(pc.i_branch_target.value) == site - 8:
                    assert jal_early_to_site and not release and not recovery
                    next_pc = site - 8
                    continue
                assert not control and not recovery
                assert int(pc.i_branch_target.value) == good
                assert bool(cpu.mispredict_recovery_pending.value) == commit
                assert bool(cpu.early_mispredict_active.value) != commit
                if commit:
                    assert jal_early_to_site and branch in pcs
                else:
                    assert int(cpu.early_mispredict_pc.value) == branch
                assert int(pc.npc_sel.value) == 1 << 3
                recovery, next_pc = s.cycle, good
            elif pc.i_pd_redirect.value:
                assert int(pc.npc_sel.value) == 1 << 4
                next_pc = target
            if len(retired) >= len(expected):
                break
    finally:
        front.dir_taken_f0.value = Release()
        front.f1_tage_cov.value = Release()
    assert waited and release, f"missed branch wait or backing call in {case}"
    assert (held >= 3) if stall else (held == 0)
    if not control:
        if delayed == target:
            assert release < request < recovery
        else:
            assert recovery == release + int(case.endswith("next"))
        assert request and reply >= request + 48 and recovery < reply < s.cycle
        assert recovery < marker < s.cycle
    assert retired == expected
    cocotb.log.info(
        "%s PD=%d held=%d recovery=%d AXI[%#x]=%d/%d marker=%d last=%d retired=%s",
        case,
        release,
        held,
        recovery,
        delayed,
        request,
        reply,
        marker,
        s.cycle,
        list(map(hex, retired)),
    )


@cocotb.test()
async def deferred_uncached_sc_takes_timer_and_retries(dut: Any) -> None:
    """Take MTIP before a deferred uncached SC without deadlocking the device shield."""
    from encoders.instruction_encode import enc_b, enc_lui, enc_mret

    def atomic_d(funct5: int, rd: int, base: int, src: int = 0) -> int:
        return (
            (funct5 << 27) | (src << 20) | (base << 15) | (3 << 12) | (rd << 7) | 0x2F
        )

    b = TrapBench(dut)
    target = 0x5000  # Low Normal (uncached) memory; SC forces sq_precise_class.
    b.program([41, 0], target)
    b.setup += [
        enc_lui(10, target >> 12),  # a0 = 0x5000 (uncached Normal address)
        *write_csr(0x304, 128),  # mie.MTIE = 1
        *write_csr(0x300, 8),  # mstatus.MIE = 1
    ]
    ack_addr = b.device_base + 0x08
    b.program(
        [
            addi(7, 0, 1),
            store(7, 1, 0x08, 3),  # MMIO ack -> bench lowers MTIP before MRET
            0x0FF0000F,  # fence iorw, iorw
            enc_mret(),
        ],
        MTVEC,
    )
    loop = [
        atomic_d(2, 11, 10),  # lr.d  a1, (a0)       [pc + 0]
        addi(11, 11, 1),  # addi  a1, a1, 1      [pc + 4]
        atomic_d(3, 5, 10, 11),  # sc.d  t0, a1, (a0)   [pc + 8]
        enc_b(0, 5, 1, -12),  # bne   t0, x0, -12    [pc + 12]
        store(11, 1, 16, 3),  # sd    a1, 16(ra)
        load(8, 10, 0, 3),  # ld    s0, 0(a0)
        store(8, 1, 24, 3),  # sd    s0, 24(ra)
        0x6F,
    ]
    pc = await b.start(loop)
    addi_pc = pc + 4
    sc_pc = pc + 8
    cpu, r = b.cpu, b.rob

    # Wait until the predecessor ADDI is ready to retire raw behind LR.D, then
    # assert MTIP on that exact edge so atomic_drain_wait_q rises one cycle
    # before int_take_armed while SC.D reaches the ROB head.
    await b.wait_for(
        lambda: (
            bool(r.head_valid.value)
            and int(r.head_pc.value) == addi_pc
            and bool(cpu.rob_commit_valid_raw.value)
        ),
        "ADDI predecessor ready to retire before uncached SC.D",
    )
    assert cpu.u_tomasulo.lq_reservation_valid.value
    assert not cpu.atomic_drain_wait_q.value and not cpu.int_take_armed.value
    assert not cpu.device_read_shield_q.value

    b.arm()
    dut.i_interrupts.value = 2  # Hold MTIP asserted until the handler clears it.
    await b.step()  # Edge T: ADDI retires raw; trap_drain_wait sampled.

    # Edge T+1 (settled before rising edge): exact deadlock race phase.
    assert b.retired == [addi_pc], f"expected ADDI retirement, got {b.retired}"
    assert bool(r.head_valid.value) and int(r.head_pc.value) == sc_pc
    assert bool(cpu.rob_head_is_amo.value)
    assert bool(cpu.rob_commit_valid.value)
    assert bool(cpu.atomic_drain_wait_q.value) and not bool(cpu.int_take_armed.value)
    assert bool(cpu.uncached_store_pending.value)
    assert bool(cpu.defer_atomic_start.value) and not bool(cpu.device_start_hold.value)
    assert not bool(cpu.device_read_shield_q.value)

    await b.step()  # Edge T+1: SC deferred; device_read_shield_q must stay clear.

    # Edge T+2: MTIP is now armed and SC issue is held; device shield must NOT
    # be set, otherwise interrupt entry and SC completion deadlock each other.
    assert bool(cpu.int_take_armed.value)
    assert bool(cpu.atomic_start_hold_q.value)
    assert not bool(cpu.device_read_shield_q.value), (
        "deadlock: deferred uncached SC acquired device_read_shield_q alongside "
        "atomic_start_hold_q"
    )

    saved = await b.wait_for_save(limit=64)
    assert saved == ("m", ((1 << 63) | 7, 0, sc_pc), MTVEC), saved
    assert all(addr != target for _, addr, _ in b.effects), (
        f"SC wrote {target:#x} before interrupt entry: {b.effects}"
    )

    # Handler acknowledges via MMIO; clear MTIP so MRET resumes and SC retries.
    assert await b.until_write(ack_addr, 1024) == 1
    dut.i_interrupts.value = 0

    readback = await b.until_write(b.device_base + 24, 2048)
    reported = [v for _, a, v in b.effects if a == b.device_base + 16]
    sc_writes = [v for _, a, v in b.effects if a == target]
    assert reported == [42] and readback == 42 and sc_writes == [42], (
        f"reported={reported}, readback={readback}, sc_writes={sc_writes}"
    )
    await b.wait_for(
        lambda: not bool(cpu.device_read_shield_q.value),
        "final MMIO report commit clears device_read_shield_q",
    )
    dut._log.info(
        "deferred uncached SC at %#x took MTIP cleanly and retried to write %d",
        sc_pc,
        readback,
    )
