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

"""Score DMA copies and fills from the AXI4-Lite command down to individual AXI bytes."""

from random import Random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from cocotb_tests.axi.axil_model import AxilMaster

SRC = 0x80000100
DST = 0x80000400
STATUS = 0x80000814
VALUE = 0xCAFE1234
OFFSET = 11
LENGTH = 164  # Six lines with four complete interior lines.


class _Memory:
    """One outstanding line, with independently accepted address and data."""

    def __init__(self, dut: Any, burst: bool, rng: Random) -> None:
        self.dut = dut
        self.rng = rng
        self.beats = 4 if burst else 1
        self.width = 32 // self.beats
        self.mem = {SRC + i: (37 * i + 13) % 256 for i in range(192)}
        self.mem.update({DST + i: 0xCC for i in range(192)})
        self.mem.update({(STATUS & ~31) + i: 0xDD for i in range(32)})
        self.starts: set[int] = set()
        self.leading: set[str] = set()

    @staticmethod
    def drive(dut: Any, **signals: int) -> None:
        """Deassert unused target inputs, including between transfers."""
        for field in (
            "arready",
            "awready",
            "wready",
            "rvalid",
            "rdata",
            "rresp",
            "rid",
            "rlast",
            "bvalid",
            "bresp",
            "bid",
        ):
            getattr(dut, "i_dma_axi_" + field).value = signals.get(field, 0)

    def sample(self, field: str) -> int:
        """Sample one master output before the active edge updates it."""
        return int(getattr(self.dut, "o_dma_axi_" + field).value)

    async def edge(self, **signals: int) -> None:
        """Drive the next edge and reject early completion or refused responses."""
        await FallingEdge(self.dut.i_clk)
        self.drive(self.dut, **signals)
        await RisingEdge(self.dut.i_clk)
        assert self.sample("rready") and self.sample("bready")
        assert not self.dut.o_irq.value

    def offers(self) -> tuple[int, int, int]:
        """Return AR, AW and W offers in that order."""
        return self.sample("arvalid"), self.sample("awvalid"), self.sample("wvalid")

    def address(self, channel: str, addr: int, tag: int) -> None:
        """Check the full header on every stalled cycle and at acceptance."""
        fields = ("addr", "id", "len", "size", "burst", "lock", "cache", "prot", "qos")
        actual = tuple(self.sample(channel + name) for name in fields)
        wrap = channel == "ar" and self.beats == 4
        assert actual == (
            addr,
            tag,
            self.beats - 1,
            self.width.bit_length() - 1,
            2 if wrap else 1,
            0,
            3,
            2,
            0,
        ), (channel, actual)

    async def start(self, read: bool) -> None:
        """Stall until the first offer so neither write channel needs the other."""
        for _ in range(24):
            await self.edge()
            if any(self.offers()):
                assert self.offers() == ((1, 0, 0) if read else (0, 1, 1))
                return
        raise AssertionError("No DMA request")

    async def read(self, line: int, fail_at: int | None) -> None:
        """Return only the addressed lanes and poison the rest on every beat."""
        addr = line + (line // 32 % self.beats) * self.width
        await self.start(True)
        self.address("ar", addr, 1)
        for remaining in reversed(range(self.rng.randint(1, 4))):
            await self.edge(arready=int(remaining == 0))
            assert self.offers() == (1, 0, 0)
            self.address("ar", addr, 1)
        self.starts.add(addr % 32)
        for beat in range(self.beats):
            for _ in range(self.rng.randrange(3)):
                await self.edge()
                assert not any(self.offers())
            lane = (addr + self.width * beat) % 32
            data = bytearray([0xE0 + beat] * 32)
            for b in range(lane, lane + self.width):
                data[b] = self.mem[line + b]
            await self.edge(
                rvalid=1,
                rid=1,
                rdata=int.from_bytes(data, "little"),
                rlast=int(beat + 1 == self.beats),
                rresp=2 if beat == fail_at else 0,
            )
            assert not any(self.offers())

    async def write(
        self,
        line: int,
        expected: dict[int, int],
        tag: int,
        data_first: bool,
        fail: bool,
    ) -> None:
        """Buffer even leading W beats, checking exact payload, strobe and WLAST."""
        await self.start(False)
        self.address("aw", line, tag)
        aw = False
        beat = 0
        received = {}

        def w_payload() -> tuple[int, int, int]:
            return self.sample("wdata"), self.sample("wstrb"), self.sample("wlast")

        held: tuple[int, int, int] | None = w_payload()
        for cycle in range(32):
            # In one order accept all W before AW, in the other stall W
            # beyond AW. Insert a gap between consecutive data beats.
            awready = not aw and (not data_first or beat == self.beats)
            wready = cycle % 2 == 0 and (data_first or cycle >= 2)
            await self.edge(awready=int(awready), wready=int(wready))
            assert self.offers() == (0, int(not aw), int(beat < self.beats))
            if not aw:
                self.address("aw", line, tag)
                if awready:
                    self.leading.add("w" if beat else "aw")
                    aw = True
            if beat < self.beats:
                payload = w_payload()
                if held is not None:
                    assert held == payload
                held = None if wready else payload
                if wready:
                    data, mask, last = payload
                    assert last == (beat + 1 == self.beats)
                    for b in range(32):
                        addr = line + b
                        active = addr in expected and b // self.width == beat
                        assert bool(mask >> b & 1) == active, (line, beat, b, mask)
                        if active:
                            received[addr] = data >> (8 * b) & 0xFF
                    beat += 1
            if aw and beat == self.beats:
                break
        assert aw and received == expected, (line, received, expected)
        for _ in range(self.rng.randint(1, 4)):
            await self.edge()
            assert not any(self.offers())
        await self.edge(bvalid=1, bid=tag, bresp=3 if fail else 0)
        assert not any(self.offers())
        if not fail:
            self.mem.update(received)


@cocotb.test(timeout_time=1, timeout_unit="ms")
async def dma_axi_transfers(dut: Any) -> None:
    """Check copies, fills and errors on both AXI transaction sizes."""
    rng = Random(0xD4A)
    regs = AxilMaster(dut, "reg_axil")
    regs.idle()
    dut.i_rst.value = 1
    _Memory.drive(dut)
    Clock(dut.i_clk, 10, unit="ns").start()
    await ClockCycles(dut.i_clk, 4)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    async def program(addr: int, value: int) -> None:
        lane = addr % 8
        await regs.write(
            addr,
            value << (8 * lane),
            15 << lane,
            aw_delay=rng.randrange(3),
            w_delay=rng.randrange(3),
        )

    async def check_idle() -> None:
        # Keep checking for extra commands even during register accesses.
        for _ in range(100000):
            await RisingEdge(dut.i_clk)
            if not active:
                assert not (
                    dut.o_dma_axi_arvalid.value
                    or dut.o_dma_axi_awvalid.value
                    or dut.o_dma_axi_wvalid.value
                )

    active = False
    monitor = cocotb.start_soon(check_idle())
    for burst in (False, True):
        for fault in ("none", "data", "status", *range(4 if burst else 1)):
            ram = _Memory(dut, burst, rng)
            for reg, value in (
                (8, SRC + OFFSET),
                (12, DST + OFFSET),
                (16, LENGTH),
                (20, 14 if burst else 6),
                (28, STATUS),
                (32, VALUE),
            ):
                await program(reg, value)
            active = True
            await program(0, 1)
            busy = cocotb.start_soon(regs.read(0))
            # Construct a flat byte copy without relying on the emitted
            # addresses, burst layout, or the design's line counters.
            image = ram.mem.copy()
            copy = {DST + i: image[SRC + i] for i in range(OFFSET, OFFSET + LENGTH)}
            count = 0
            for n in range(6):
                bad_r = fault if n == 1 and isinstance(fault, int) else None
                await ram.read(SRC + 32 * n, bad_r)
                if bad_r is not None:
                    break
                line = DST + 32 * n
                expected = {a: v for a, v in copy.items() if line <= a < line + 32}
                bad_b = fault == "data" and n == 1
                await ram.write(line, expected, 2, bool(n % 2), bad_b)
                if bad_b:
                    break
                count += 1
            else:
                assert ram.leading == {"aw", "w"}
                assert ram.starts == ({0, 8, 16, 24} if burst else {0})
                status = dict(enumerate(VALUE.to_bytes(4, "little"), STATUS))
                await ram.write(STATUS & ~31, status, 3, True, fault == "status")
                if fault == "none":
                    image.update(status)
            image.update({a: v for a, v in copy.items() if a < DST + 32 * count})
            assert ram.mem == image
            await FallingEdge(dut.i_clk)
            ram.drive(dut)
            active = False
            await ClockCycles(dut.i_clk, 12)
            assert await busy == 1
            assert dut.o_irq.value
            assert await regs.read(0) == (10 if fault == "none" else 12), fault
            assert await regs.read(32) >> 32 == count
            await program(4, 1)
            assert not dut.o_irq.value and await regs.read(0) == 0

        # One fill needs both masks in a single line. The other touches
        # just one byte at each end and wraps the pattern in the middle.
        for first, length, status_offset in ((27, 3, 20), (31, 34, 68)):
            ram = _Memory(dut, burst, rng)
            pattern = 0xFFFF_FFFE
            for reg, value in (
                (12, DST + first),
                (16, length),
                (20, 15 if burst else 7),
                (24, pattern),
                (28, DST + status_offset),
                (32, VALUE),
            ):
                await program(reg, value)
            active = True
            await program(0, 1)
            # Stall both channels while programming the next command.
            await ram.start(False)
            await program(16, 0)
            await program(20, 0)
            await program(24, 1)
            await program(28, STATUS)
            assert await regs.read(0) == 1

            image = ram.mem.copy()
            fill = {}
            for i in range(first, first + length):
                word = pattern + i // 4 - first // 4
                fill[DST + i] = (word >> (8 * (i % 4))) & 0xFF
            lines = sorted({addr & ~31 for addr in fill})
            for n, line in enumerate(lines):
                expected = {a: v for a, v in fill.items() if line <= a < line + 32}
                await ram.write(line, expected, 2, bool(n % 2), False)
            # A distinct status write shares the last data line.
            status = dict(enumerate(VALUE.to_bytes(4, "little"), DST + status_offset))
            await ram.write(lines[-1], status, 3, True, False)
            image.update(fill)
            image.update(status)
            assert ram.mem == image
            await FallingEdge(dut.i_clk)
            ram.drive(dut)
            active = False
            await ClockCycles(dut.i_clk, 12)
            assert dut.o_irq.value and await regs.read(0) == 10
            assert await regs.read(32) >> 32 == len(lines)
            await program(4, 1)
            assert not dut.o_irq.value and await regs.read(0) == 0
    monitor.cancel()
