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

"""Drive cpu_top's external ports and check memory effects and retirement."""

from typing import Any

import os

from collections import Counter, deque
from collections.abc import Callable

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.integration.memory_order import (
    DELAYS,
    NOP,
    SPIN,
    Trace,
    put,
    signals,
    word,
)


NORMAL_CACHE = os.environ.get("FROST_TEST_NORMAL_CACHE") == "1"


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


class System:
    """Drive the public interfaces and track external transactions."""

    def __init__(self, dut: Any, boot: int = 0x1000, coherence: bool = False) -> None:
        """Initialize the interface and scoreboard."""
        self.dut = dut
        self.boot = boot
        self.coherence = coherence
        self.coherent_requests: list[tuple[int, int]] = []
        self.coherent_responses: list[tuple[int, int, int]] = []
        self.before_edge: Callable[[], None] | None = None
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
        self.error_reads: set[int] = set()
        self.error_writes: set[int] = set()
        # Directed schedules count extra stalls from the first valid AR and
        # response latency from acceptance. Keep the original defaults otherwise.
        self.ar_stalls: int | None = None
        self.ar_waited = 0
        self.read_latency: Callable[[int], int] | None = None
        self.write_latency = 43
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

    async def reset(self) -> None:
        """Reset the device and initialize its inputs."""
        inputs = dict(
            rst=1,
            axi_rst=1,
            boot_addr=self.boot,
            interrupts=0,
            seip=0,
            mtime=0,
            disable_branch_prediction=0,
            dbg_haltreq=0,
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
                not reset and self.cycle % period == 0
            )
        if self.ar_stalls is not None:
            d.i_axi_arready.value = int(not reset and self.ar_waited == self.ar_stalls)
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
                self.transactions.append((self.cycle, "read", addr, size, cache, prot))
                value = sum(
                    self.memory.get((addr & ~63) + n, 0) << (8 * n) for n in range(64)
                )
                if addr == self.device_base + 4:
                    assert size == 0 and cache == 0
                    self.pops += 1
                    value = 0xA5 << 32
                status = 2 if addr in self.error_reads else 0
                latency = (
                    self.read_latency(addr) if self.read_latency else 9 + ident % 11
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
            status = 2 if addr in self.error_writes else 0
            if status == 0 and (cache != 0 or addr in self.device_registers):
                for n in range(64):
                    if (strb >> n) & 1:
                        self.memory[(addr & ~63) + n] = (value >> (8 * n)) & 255
            self.replies.append((self.cycle + self.write_latency, ident, status, addr))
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


def csr(rd: int, rs: int, number: int, operation: int = 1) -> int:
    """Encode a CSR instruction."""
    return (number << 20) | (rs << 15) | (operation << 12) | (rd << 7) | 0x73


def trap_program(s: System, body: list[int]) -> int:
    """Set mtvec and report architectural mcause, mepc and mtval through MMIO."""
    setup = [0x00000517, addi(10, 10, 0x100), csr(0, 10, 0x305), 0x400000B7]
    s.program(setup + body + [addi(2, 0, 0xEE), store(2, 1, 8, 0), 0x0000006F])
    s.program(
        [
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


@cocotb.test()
async def device_read_error_is_precise_access_fault(dut: Any) -> None:
    """Check device read error is precise access fault."""
    s = System(dut)
    fault_pc = trap_program(s, [load(3, 1, 4, 4)])
    s.error_reads.add(0x40000004)
    await s.reset()
    # mtval holds the load's virtual address.
    assert await s.until_write(0x40000020) == 0x40000004
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 5
    assert values[0x40000018] == fault_pc
    assert 0x40000008 not in values
    assert s.pops == 1


@cocotb.test()
async def device_write_error_is_precise_access_fault(dut: Any) -> None:
    """Check device write error is precise access fault."""
    s = System(dut)
    fault_pc = trap_program(s, [store(0, 1, 0, 0)])
    s.error_writes.add(0x40000000)
    await s.reset()
    assert await s.until_write(0x40000020) == 0x40000000
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 7
    assert values[0x40000018] == fault_pc
    assert 0x40000008 not in values
    assert sum(addr == 0x40000000 for _, addr, _ in s.effects) == 1


@cocotb.test()
async def cached_read_error_reaches_the_pipeline(dut: Any) -> None:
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
    assert await s.until_write(0x40000020) == 0x80000000
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 5
    assert values[0x40000018] == fault_pc
    assert 0x40000008 not in values


@cocotb.test()
async def instruction_bus_error_is_instruction_access_fault(dut: Any) -> None:
    """Check instruction bus error is instruction access fault."""
    s = System(dut)
    # Jump to another uncached block, after mtvec and the reporting base exist.
    target = s.boot + 0x200
    trap_program(s, [0x00000617, addi(12, 12, 0x1F0), (12 << 15) | 0x67])
    s.error_reads.add(target)
    await s.reset()
    await s.until_write(0x40000020)
    values = {addr: value for _, addr, value in s.effects}
    assert values[0x40000010] == 1
    assert values[0x40000018] == target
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


class _FenceInversionError(Exception):
    """Only a forbidden pair of completed observations may satisfy an expected failure."""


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
            s.read_latency = lambda addr: offset + 2 if addr == pointer else 1 + delay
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


# A strict Normal load can retire its old response across a selected read fence.
@cocotb.test(skip=NORMAL_CACHE, expect_error=_FenceInversionError)
@cocotb.parametrize(name=["r,r", "tso", "i,i"])
async def fence3_strict_normal_mp(dut: Any, name: str) -> None:
    """Observe a peer publishing Normal data then a Normal flag."""
    fences = {"r,r": 0x0220000F, "tso": 0x8330000F, "i,i": 0x0880000F}
    await _strict_order(dut, "load", name, fences[name])


# The younger Normal read can retain stale data across a Device input fence.
@cocotb.test(skip=NORMAL_CACHE, expect_error=_FenceInversionError)
async def fence3_strict_normal_input(dut: Any) -> None:
    """Read a Device flag that follows publication of Normal data."""
    await _strict_order(dut, "input", "i,r", 0x0820000F)


# The younger Normal read can retire before the peer observes the older store.
@cocotb.test(skip=NORMAL_CACHE, expect_error=_FenceInversionError)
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
    ar, read, b = delays
    t = Trace(s, read)
    loop.attach(t)
    s.ar_stalls = ar
    s.read_latency = lambda a: 1 + read + (align if a == addr + 64 else 0)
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
        # cycle as the older cold DDR response.
        for align in range(11, 16):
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
