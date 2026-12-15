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

"""Check coherent DMA errors, interrupt lifetime and copy ordering."""

from typing import Any
import cocotb
from cocotb.triggers import Timer


class Bench:
    """Collect accepted requests and delay each line response."""

    def __init__(self, dut: Any) -> None:
        """Initialize the request scoreboard."""
        self.dut = dut
        self.requests: list[tuple[int, int, int]] = []
        self.write_data = 0
        self.strobes = 0

    async def step(self, **inputs: int) -> None:
        """Clock once and record a coherent request only on its handshake."""
        self.dut.i_clk.value = 0
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        await Timer(5, unit="ns")
        if int(self.dut.o_dma_req_valid.value) and int(self.dut.i_dma_req_ready.value):
            if int(self.dut.o_dma_req_write.value):
                self.write_data = int(self.dut.o_dma_req_wdata.value)
                self.strobes = int(self.dut.o_dma_req_wstrb.value)
            self.requests.append(
                (
                    int(self.dut.o_dma_req_write.value),
                    int(self.dut.o_dma_req_addr.value),
                    int(self.dut.o_dma_req_id.value),
                )
            )
        self.dut.i_clk.value = 1
        await Timer(5, unit="ns")

    async def wr(self, offset: int, data: int) -> None:
        """Write one register through the native MMIO interface."""
        await self.step(wr_en=1, wr_offset=offset, wr_data=data, wr_strb=0xF)
        await self.step(wr_en=0)


@cocotb.test()
async def bus_errors_abort_without_success_status_or_later_writes(dut: Any) -> None:
    """Check the read, data-write and status-write failure boundaries."""
    for fail_at in range(3):
        b = Bench(dut)
        for signal in dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await b.step(rst=1)
        await b.step()
        await b.step(rst=0, dma_req_ready=1)
        for off, value in (
            (8, 0x80000100),
            (12, 0x80000200),
            (16, 32),
            (20, 6),
            (28, 0x80000300),
            (32, 0x12345678),
            (0, 1),
        ):
            await b.wr(off, value)
        for index in range(fail_at + 1):
            for _ in range(20):
                if len(b.requests) > index:
                    break
                await b.step()
            else:
                raise AssertionError("DMA did not issue its next request")
            for _ in range(5):
                await b.step()
                assert len(b.requests) == index + 1
            ident = b.requests[index][2]
            await b.step(
                dma_resp_valid=1,
                dma_resp_id=ident,
                dma_resp_error=int(index == fail_at),
                dma_resp_rdata=0xA5,
            )
            await b.step(dma_resp_valid=0, dma_resp_error=0)
        for _ in range(15):
            await b.step()
        dut.i_rd_offset.value = 0
        await Timer(1, unit="ns")
        assert int(dut.o_rd_pair.value) & 15 == 12  # ERROR + IRQ, no BUSY or DONE
        assert len(b.requests) == fail_at + 1
        assert b.requests[0][:2] == (0, 0x80000100)
        if fail_at >= 1:
            assert b.requests[1][:2] == (1, 0x80000200)
        if fail_at == 2:
            assert b.requests[2][:2] == (1, 0x80000300)


BASE = 0x81000000
LINE = 32
PATTERN = 0x11223344
CTRL, ACK, SRC, DST = 0x00, 0x04, 0x08, 0x0C
LENGTH, MODE, PATTERN_REG, LINES = 0x10, 0x14, 0x18, 0x24


class LineBench(Bench):
    """Return each accepted line's ID five clocks later and commit writes then."""

    def __init__(self, dut: Any) -> None:
        """Keep a guard line on each side of the largest fill."""
        super().__init__(dut)
        self.memory = bytearray([0xDA] * (10 * LINE))
        self.ctrl: list[int] = []
        self.events: list[tuple[str, int, int]] = []
        self.reply_at = 0

    async def reset(self) -> None:
        """Start idle with the line port always ready and CTRL selected."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await self.step(rst=1)
        await self.step(rst=0, dma_req_ready=1)
        assert self.ctrl[-1] == 0

    async def step(self, **inputs: int) -> None:
        """Sample CTRL and the IRQ pin on every edge, including both edges of wr."""
        edge = len(self.ctrl) + 1
        assert edge <= 2048, "DMA trial exceeded 2048 clocks"
        count = len(self.requests)
        inputs["dma_resp_valid"] = int(edge == self.reply_at)
        if edge == self.reply_at:
            write, addr, ident = self.requests[-1]
            offset = LINE + addr - BASE
            inputs["dma_resp_id"] = ident
            if write:
                for i in range(LINE):
                    if self.strobes >> i & 1:
                        self.memory[offset + i] = self.write_data >> (8 * i) & 0xFF
                self.events.append(("B", addr - BASE, edge))
            else:
                inputs["dma_resp_rdata"] = int.from_bytes(
                    self.memory[offset : offset + LINE], "little"
                )
        await super().step(**inputs)
        if len(self.requests) != count:
            assert edge > self.reply_at, "Request preceded previous completion"
            write, addr, _ = self.requests[-1]
            assert BASE <= addr < BASE + 8 * LINE and addr % LINE == 0
            self.events.append(("W" if write else "R", addr - BASE, edge))
            self.reply_at = edge + 5
        ctrl = int(self.dut.o_rd_pair.value)
        assert ctrl >> 3 == int(self.dut.o_irq.value)
        self.ctrl.append(ctrl)

    async def start(self, before: int, busy: int, done: int, lines: int) -> None:
        """Check the pre-START state, every BUSY edge, completion and LINES."""
        assert self.ctrl[-1] == before, f"Uncovered START with CTRL={before:#x}"
        start = len(self.ctrl)
        await self.wr(CTRL, 1)
        while self.ctrl[-1] & 1:
            assert len(self.ctrl) - start < 512, "DMA did not finish"
            assert len(self.ctrl) - max(self.reply_at, start) < 32, "Missing request"
            await self.step()
        trace = self.ctrl[start:]
        cocotb.log.info(
            "START@%d CTRL=%x->%x->%x (%d BUSY clocks) o_irq=%d->%d->%d",
            start + 1,
            before,
            trace[0],
            trace[-1],
            trace.count(busy) if busy else 0,
            before >> 3,
            trace[0] >> 3,
            trace[-1] >> 3,
        )
        if busy:
            assert trace == [busy] * (len(trace) - 1) + [done], trace
        else:
            assert trace == [done, done], trace  # Rejected on START.
        assert self.reply_at < len(self.ctrl)
        self.dut.i_rd_offset.value = LINES
        await Timer(1, unit="ns")
        assert int(self.dut.o_rd_pair.value) >> 32 == lines
        self.dut.i_rd_offset.value = CTRL
        await Timer(1, unit="ns")

    async def fill(
        self, length: int, dst: int, *, enable_irq: bool, pending: bool = False
    ) -> None:
        """Check the fill's writes and every byte, including preserved neighbors."""
        before = 0xA if pending else 0
        program = len(self.ctrl)
        count = len(self.requests)
        # Change only MODE on the zero-length restart. Use a different pattern
        # on a second data transfer so the first line must be overwritten.
        pattern = PATTERN if enable_irq else PATTERN + 0x100
        if enable_irq or length:
            await self.wr(DST, dst)
            await self.wr(PATTERN_REG, pattern)
            await self.wr(LENGTH, length)
        await self.wr(MODE, 5 if enable_irq else 1)
        assert all(ctrl == before for ctrl in self.ctrl[program:])
        expected = self.memory.copy()
        if dst == 0:
            await self.start(before, 0, 0xC, 0)
            assert len(self.requests) == count
        else:
            await self.start(
                before, 9 if pending else 1, 0xA if enable_irq else 2, length // LINE
            )
            assert [req[:2] for req in self.requests[count:]] == [
                (1, dst + off) for off in range(0, length, LINE)
            ]
            for off in range(0, length, 4):
                word = pattern + off // 4
                expected[LINE + off : LINE + off + 4] = word.to_bytes(4, "little")
        assert self.memory == expected

    async def ack(self) -> None:
        """Require an idle ACK to clear all flags and the pin within two clocks."""
        await self.wr(ACK, 1)
        assert self.ctrl[-1] == 0


@cocotb.test()
async def dma_irq_restart_without_ack(dut: Any) -> None:
    """Check IRQ replacement on completion and preservation on a rejected START."""
    for first, second, dst, ack in (
        (0, 0, BASE, False),
        (32, 256, BASE, False),
        (32, 32, 0, False),
        (32, 256, BASE, True),
    ):
        b = LineBench(dut)
        await b.reset()
        await b.fill(first, BASE, enable_irq=True)
        assert b.ctrl[-1] == 0xA and int(dut.o_irq.value)
        if ack:
            await b.ack()
        await b.fill(second, dst, enable_irq=False, pending=not ack)
        await b.ack()
        rises = sum(not (a & 8) and bool(z & 8) for a, z in zip(b.ctrl, b.ctrl[1:]))
        assert rises == 1
        assert len(b.requests) == (first + (second if dst else 0)) // LINE
        cocotb.log.info(
            "Fills %d/%d DST=%#x ACK before reuse=%s writes=%d IRQ rises=%d",
            first,
            second,
            dst,
            ack,
            len(b.requests),
            rises,
        )


@cocotb.test()
async def dma_copy_line_order(dut: Any) -> None:
    """Check both overlap directions and a disjoint copy against fresh lines."""
    for src, dst in ((0, 32), (0, 128), (32, 0)):
        b = LineBench(dut)
        await b.reset()
        for i, byte in enumerate((0x11, 0x22, 0x33), 1):
            b.memory[i * LINE : (i + 1) * LINE] = bytes([byte]) * LINE
        expected = b.memory.copy()
        original = expected[LINE + src : LINE + src + 64]
        await b.wr(SRC, BASE + src)
        await b.wr(DST, BASE + dst)
        await b.wr(LENGTH, 64)
        await b.wr(MODE, 0)
        await b.start(0, 1, 2, 2)
        assert [(op, off) for op, off, _ in b.events] == [
            ("R", src),
            ("W", dst),
            ("B", dst),
            ("R", src + LINE),
            ("W", dst + LINE),
            ("B", dst + LINE),
        ]
        assert b.events[2][2] < b.events[3][2], "Missing B before second read"
        dest = slice(LINE + dst, LINE + dst + 64)
        actual = b.memory[dest]
        cocotb.log.info(
            "DMA %s original=%s destination=%s DONE LINES=2",
            b.events,
            original[::LINE].hex(),
            actual[::LINE].hex(),
        )
        expected[dest] = original[:LINE] * 2 if dst == src + LINE else original
        assert b.memory == expected
