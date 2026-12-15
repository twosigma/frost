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

"""Run instructions through cpu_top's external ports and check memory and trap ownership."""

from typing import Any

import os

from collections import Counter, deque
from collections.abc import Callable

import cocotb
from cocotb.triggers import Timer
from cocotb_tests.cache.l2_index import l2_alias

from encoders.instruction_encode import enc_amoadd_w


NORMAL_CACHE = os.environ.get("FROST_TEST_NORMAL_CACHE") == "1"
DATA = 0x80000000
MTVEC = 0x1400
STVEC = 0x1600
M_SEED = (5, 0x110, 0x220)
S_SEED = (6, 0x330, 0x440)
Trap = tuple[int, int, int]
WRITE_RESPONSE_DELAY = 43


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
        self.replies: list[tuple[int, int, int, int]] = []
        self.r: tuple[int, int, int, int] | None = None
        self.b: tuple[int, int, int, int] | None = None
        self.transactions: list[tuple[int, str, int, int, int, int]] = []
        self.completed_writes: list[tuple[int, int]] = []
        self.effects: list[tuple[int, int, int]] = []
        self.read_latency: dict[int, int] = {}
        self.error_reads: set[int] = set()
        self.error_writes: set[int] = set()
        self.error_status = 2  # SLVERR
        self.pops = 0
        self.held: dict[str, tuple[int, ...]] = {}
        self.allow_fatal = False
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

    async def step(self, reset: bool = False) -> None:
        """Advance one clock edge and sample the interface."""
        d = self.dut
        d.i_clk.value = 0
        self.cycle += 1
        for name, period in (("ar", 5), ("aw", 7), ("w", 3)):
            getattr(d, f"i_axi_{name}ready").value = int(
                not reset
                and (self.fast_axi or self.always_ready or self.cycle % period == 0)
            )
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
                self.transactions.append((self.cycle, "read", addr, size, cache, prot))
                value = sum(
                    self.memory.get((addr & ~63) + n, 0) << (8 * n) for n in range(64)
                )
                if addr == self.device_base + 4:
                    assert size == 0 and cache == 0
                    self.pops += 1
                    value = 0xA5 << 32
                status = self.error_status if addr in self.error_reads else 0
                latency = self.read_latency.get(
                    addr, 1 if self.fast_axi else 9 + ident % 11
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
            status = self.error_status if addr in self.error_writes else 0
            if status == 0 and cache != 0:
                for n in range(64):
                    if (strb >> n) & 1:
                        self.memory[(addr & ~63) + n] = (value >> (8 * n)) & 255
            self.replies.append(
                (
                    self.cycle + (1 if self.fast_axi else WRITE_RESPONSE_DELAY),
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
        [
            0x400000B7,
            addi(2, 0, 0x5A),
            store(2, 1, 0, 0),
            0x0FF0000F,
            load(3, 1, 4, 4),
            store(3, 1, 0x10, 0),
            0x80000237,
            (32 << 20) | (4 << 15) | (1 << 12) | (4 << 7) | 0x13,
            (32 << 20) | (4 << 15) | (5 << 12) | (4 << 7) | 0x13,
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


def trap_program(
    s: System, body: list[int], *, trap_prefix: tuple[int, ...] = ()
) -> int:
    """Set mtvec and run optional handler instructions before reporting the trap CSRs."""
    setup = [0x00000517, addi(10, 10, 0x100), csr(0, 10, 0x305), 0x400000B7]
    s.program(setup + body + [addi(2, 0, 0xEE), store(2, 1, 8, 0), 0x0000006F])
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
        s.program([addi(1, 0, 0x58), instruction, 0x0000006F])
        s.program(
            [
                0x400000B7,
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
        assert values[0x40000018] == s.boot + 4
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
        load(5, 4, 0, 3),
    ]
    fault_pc = trap_program(s, body) + 12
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
    trap_program(s, [0x00000617, addi(12, 12, 0x1F0), (12 << 15) | 0x67])
    s.error_reads.add(target)
    await s.reset()
    errors = watch_errors(s, status)
    assert await s.until_write(0x40000020) == target
    assert errors == [("R", status)]
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 1
    assert values[0x40000018] == target
    assert 0x40000008 not in values


class RetriedFetchError(AssertionError):
    """A same-PC redirect discards the owned SLVERR and executes the retried EBREAK."""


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
    invalidated = False

    def observe() -> None:
        nonlocal branch, retarget, error, retry, invalidated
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
                invalidated = bool(dut.hart.normal_fetch_invalidate.value)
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
    if (
        not NORMAL_CACHE
        and invalidated
        and not valid
        and retry
        and saved == ("m", (3, target, target), MTVEC)
    ):
        raise RetriedFetchError("EBREAK executed after the failed fetch was repeated")
    assert saved == ("m", (1, target, target), MTVEC)
    assert len(reads) == 1 and not retry, f"redundant fetch at {target:#x}: {reads}"
    return 0


@cocotb.test(expect_error=() if NORMAL_CACHE else RetriedFetchError)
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
    s.program([0x400000B7, load(3, 1, 4, 4), 0x0000006F])
    s.program(
        [
            0x400000B7,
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
        code = [0x400000B7, 0x00005237, 0x000062B7, load(2, 5, 0, 3)]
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
