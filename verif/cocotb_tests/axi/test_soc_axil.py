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

"""Exercise the SoC's MMIO and AXI4-Lite windows through its public AXI port."""

import os

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import (
    FallingEdge,
    ReadOnly,
    ReadWrite,
    RisingEdge,
    Timer,
    with_timeout,
)

from cocotb_tests.axi.streams import Streams, Trace
from cocotb_tests.axi.timer import MASK32, MTIME, MTIMECMP, TimerModel

from cocotb_tests.test_real_program import fail_on_nic_access


class Bench:
    """Drive one CPU-side AXI transaction at a time."""

    def __init__(self, dut: Any) -> None:
        """Bind the public SoC interface."""
        self.dut = dut
        self.bus_bytes = len(dut.i_axi_wstrb)
        self.cpu_period = int(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS", "0"))
        self.clock = dut.i_cpu_clk if self.cpu_period else dut.i_clk
        self.period = self.cpu_period or 10000

    async def step(self, **inputs: int) -> dict[str, int]:
        """Sample the CPU-facing bus before advancing its clock."""
        self.clock.value = 0
        for name, value in inputs.items():
            getattr(self.dut, "i_" + name).value = value
        await Timer(self.period // 2, unit="ps")
        names = (
            "awready",
            "wready",
            "bvalid",
            "bresp",
            "bid",
            "arready",
            "rvalid",
            "rresp",
            "rid",
            "rdata",
            "rlast",
        )
        result = {name: int(getattr(self.dut, "o_axi_" + name).value) for name in names}
        self.clock.value = 1
        await Timer(self.period - self.period // 2, unit="ps")
        return result

    async def reset(self) -> None:
        """Reset both the subsystem and CPU-facing AXI bus."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = Immediate(0)
        await ReadWrite()
        if self.cpu_period:
            Clock(self.dut.i_clk, 3000, unit="ps").start()
            await Timer(700, unit="ps")
        for _ in range(20 if self.cpu_period else 5):
            await self.step(rst=1, ddr_axi_rst=1, power_on_rst=1)
        for _ in range(30 if self.cpu_period else 4):
            await self.step(
                rst=0,
                ddr_axi_rst=0,
                power_on_rst=0,
                axi_awburst=1,
                axi_arburst=1,
                axi_wlast=1,
                axi_awid=(1 << len(self.dut.i_axi_awid)) - 1,
                axi_arid=1,
            )

    async def address(self, channel: str, addr: int, size: int) -> None:
        """Send one address and wait for its handshake."""
        for _ in range(50):
            s = await self.step(
                **{
                    f"axi_{channel}valid": 1,
                    f"axi_{channel}addr": addr,
                    f"axi_{channel}size": size,
                }
            )
            if s[f"{channel}ready"]:
                getattr(self.dut, f"i_axi_{channel}valid").value = 0
                return
        raise AssertionError("CPU AXI address timed out")

    async def write(
        self,
        addr: int,
        data: int,
        size: int = 2,
        strb: int | None = None,
        reset_delay: int | None = None,
        status: int = 0,
        reset_after_response: bool = False,
        *,
        replicate: bool = False,
    ) -> None:
        """Complete a write, holding B and optionally resetting its slave."""
        await self.address("aw", addr, size)
        lane = addr & (self.bus_bytes - 1)
        if replicate:
            width = 1 << size
            data = int.from_bytes(
                data.to_bytes(width, "little") * (self.bus_bytes // width), "little"
            )
        else:
            data <<= lane * 8
        strobe = (((1 << (1 << size)) - 1) if strb is None else strb) << lane
        for _ in range(50):
            s = await self.step(axi_wvalid=1, axi_wdata=data, axi_wstrb=strobe)
            if s["wready"]:
                self.dut.i_axi_wvalid.value = 0
                break
        else:
            raise AssertionError("CPU AXI W timed out")
        await self.response("b", status, reset_delay, reset_after_response)

    async def read(
        self,
        addr: int,
        size: int = 2,
        status: int = 0,
        reset_delay: int | None = None,
        reset_after_response: bool = False,
    ) -> int:
        """Read a register pair and hold the response under CPU backpressure."""
        await self.address("ar", addr, size)
        s = await self.response("r", status, reset_delay, reset_after_response)
        return (s["rdata"] >> (8 * (addr & (self.bus_bytes - 1)))) & (
            (1 << (8 << size)) - 1
        )

    def set_fabric_reset(self, value: int) -> None:
        """Pulse the DDR transport independently of the external core reset."""
        self.dut.i_ddr_axi_rst.value = value

    async def expected_reset_read(self, value: int) -> int:
        """Predict data from register response acceptance or reset cancellation."""
        for _ in range(100):
            await FallingEdge(self.dut.i_clk)
            await Timer(1, unit="ps")
            reset = int(self.dut.rst_core.value)
            accepted = int(self.dut.reg_axil_rvalid.value) & int(
                self.dut.reg_axil_rready.value
            )
            if int(self.dut.local_state_q.value) == 5 and (reset or accepted):
                return 0 if reset else value
        raise AssertionError("Register read did not complete in the SoC domain")

    async def pulse_reset(self, delay: int, wait_for_register: bool) -> None:
        """Reset the register path at a selected SoC clock edge."""
        if wait_for_register:
            for _ in range(100):
                await FallingEdge(self.dut.i_clk)
                if int(self.dut.local_state_q.value) == 5:
                    break
            else:
                raise AssertionError("Register request did not reach AXI4-Lite")
        for _ in range(delay + 1):
            await FallingEdge(self.dut.i_clk)
        self.dut.i_rst.value = 1
        for _ in range(4):
            await FallingEdge(self.dut.i_clk)
        self.dut.i_rst.value = 0

    async def response(
        self,
        channel: str,
        status: int,
        reset_delay: int | None,
        reset_after_response: bool,
    ) -> dict[str, int]:
        """Hold a response through backpressure and an optional reset pulse."""
        cycle = 0
        reset_start = reset_delay
        reset_task = (
            cocotb.start_soon(self.pulse_reset(reset_delay, True))
            if self.cpu_period and reset_delay is not None
            else None
        )
        address_channel = "aw" if channel == "b" else "ar"
        expected_id = int(getattr(self.dut, f"i_axi_{address_channel}id").value)

        async def step(**inputs: int) -> dict[str, int]:
            nonlocal cycle
            if not self.cpu_period:
                inputs["rst"] = int(
                    reset_start is not None and reset_start <= cycle < reset_start + 4
                )
            cycle += 1
            return await self.step(**inputs)

        for _ in range(100):
            sample = await step()
            if sample[channel + "valid"]:
                assert sample[channel + "resp"] == status
                assert sample[channel + "id"] == expected_id
                if channel == "r":
                    assert sample["rlast"]
                if reset_after_response:
                    if self.cpu_period:
                        reset_task = cocotb.start_soon(self.pulse_reset(1, False))
                    else:
                        reset_start = cycle + 1
                for _ in range(4):
                    held = await step()
                    assert held[channel + "valid"]
                    assert held[channel + "resp"] == sample[channel + "resp"]
                    assert held[channel + "id"] == expected_id
                    if channel == "r":
                        assert held["rdata"] == sample["rdata"] and held["rlast"]
                accepted = await step(**{f"axi_{channel}ready": 1})
                assert accepted[channel + "valid"]
                assert accepted[channel + "resp"] == status
                assert accepted[channel + "id"] == expected_id
                if channel == "r":
                    assert accepted["rdata"] == sample["rdata"] and accepted["rlast"]
                await step(**{f"axi_{channel}ready": 0})
                if reset_task is not None:
                    for _ in range(100):
                        if reset_task.done():
                            await reset_task
                            break
                        await step()
                    else:
                        raise AssertionError("Register reset did not complete")
                else:
                    while reset_start is not None and cycle < reset_start + 4:
                        await step()
                for _ in range(30 if self.cpu_period else 1):
                    await self.step(rst=0)
                return accepted
        raise AssertionError(f"CPU AXI {channel.upper()} timed out")


@cocotb.test()
async def fifo_reads(dut: Any) -> None:
    """Mask empty lanes and capture the last word before its one-shot pop."""
    b = Bench(dut)
    await b.reset()
    streams = Streams(
        "soc/fifo_reads", os.environ.get("FROST_RANDOM_START_SEED", "fifo_reads")
    )
    rng, empty = streams.rng("words"), streams.rng("empty")
    trace = Trace("soc/fifo_reads")
    queues: list[list[int]] = [[], []]
    pops = [0, 0]

    def drive() -> None:
        for lane in range(2):
            getattr(dut, f"i_fifo{lane}_empty").value = int(not queues[lane])
            getattr(dut, f"i_fifo{lane}_rd_data").value = (
                queues[lane][0] if queues[lane] else empty.getrandbits(32) | 1
            )

    async def pop() -> None:
        cycle = 0
        while True:
            await RisingEdge(dut.i_clk)
            cycle += 1
            for lane in range(2):
                if int(getattr(dut, f"o_fifo{lane}_rd_en").value):
                    trace.transfer(cycle, lane)
                    pops[lane] += 1
                    if queues[lane]:
                        queues[lane].pop(0)
            await Timer(1, unit="ps")
            drive()

    task = cocotb.start_soon(pop())
    try:
        for words in (
            (0, 0xFFFFFFFF),
            (0xFFFFFFFF, 0),
            (rng.getrandbits(32), rng.getrandbits(32)),
        ):
            for empty_mask in range(4):
                for addr, size in ((0x40000008, 2), (0x4000000C, 2), (0x40000008, 3)):
                    queues[:] = [
                        [] if empty_mask & (1 << lane) else [words[lane]]
                        for lane in range(2)
                    ]
                    drive()
                    for _ in range(2):
                        expected = [q[0] if q else 0 for q in queues]
                        lane = (addr >> 2) & 1
                        value = (
                            expected[0] | (expected[1] << 32)
                            if size == 3
                            else expected[lane]
                        )
                        trace.request(addr, size, expected)
                        before = pops.copy()
                        assert await b.read(addr, size) == value
                        assert pops[lane] == before[lane] + 1
                        assert pops[1 - lane] == before[1 - lane]
    finally:
        trace.report()
        task.cancel()


@cocotb.test()
@cocotb.parametrize(timer=["mtimecmp", "mtime"], size=[0, 1])
async def timer_narrow_store(dut: Any, timer: str, size: int) -> None:
    """Preserve unselected timer bytes across the native and CLINT aliases."""
    b = Bench(dut)
    await b.reset()
    # Check mtime's high word so normal ticks cannot change the readback.
    if timer == "mtime":
        clint, native, shift = 0x4001_BFF8, 0x4000_0010, 32
    else:
        clint, native, shift = 0x4001_4000, 0x4000_0018, 0
    write, read = (clint, native) if size == 0 else (native, clint)
    await b.write(write, 0x1234_5678 << shift, size=3)
    assert (await b.read(read, size=3)) >> shift == 0x1234_5678
    assert not (int(dut.o_cpu_interrupts.value) & 0b010)

    offset, expected = (1, 0x1234_0078) if size == 0 else (2, 0x0000_5678)
    addr = write + shift // 8 + offset
    await b.write(addr, 0, size=size)
    actual = (await b.read(read, size=3)) >> shift
    dut._log.info(
        "%s write zero at %#x size=%d read=%#010x expected=%#010x MTIP=%d",
        timer,
        addr,
        size,
        actual,
        expected,
        (int(dut.o_cpu_interrupts.value) >> 1) & 1,
    )
    assert actual == expected
    assert not (int(dut.o_cpu_interrupts.value) & 0b010)


@cocotb.test()
async def timer_write_timing(dut: Any) -> None:
    """Check the tick, compare writes, triage pulse and registered MTIP."""
    b = Bench(dut)
    await b.reset()
    time_native, time_clint = 0x4000_0010, 0x4001_BFF8
    cmp_native, cmp_clint = 0x4000_0018, 0x4001_4000
    seen: set[tuple[int, int]] = set()

    async def check_edges() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            await ReadOnly()
            addr = int(dut.data_memory_address_registered.value) & ~7
            strb = int(dut.data_memory_byte_write_enable_registered.value)
            data = int(dut.data_memory_write_data_registered.value)
            time = int(dut.mtime.value)
            compare = int(dut.mtimecmp.value)
            compare_write = bool(strb and addr in (cmp_native, cmp_clint))
            assert int(dut.mtimecmp_write_pulse.value) == compare_write
            mask = sum(0xFF << (8 * lane) for lane in range(8) if strb & (1 << lane))
            if strb and addr in (time_native, time_clint, cmp_native, cmp_clint):
                seen.add((addr, strb))
            expected_time = (
                (time & ~mask) | (data & mask)
                if strb and addr in (time_native, time_clint)
                else (time + 1) & ((1 << 64) - 1)
            )
            expected_compare = (
                (compare & ~mask) | (data & mask) if compare_write else compare
            )
            await RisingEdge(dut.i_clk)
            await ReadOnly()
            assert int(dut.mtime.value) == expected_time
            assert int(dut.mtimecmp.value) == expected_compare
            assert int(dut.mtip_registered.value) == (time >= compare)

    monitor = cocotb.start_soon(check_edges())
    try:
        await b.write(cmp_clint, 0x0000_0001_0000_0000, size=3)
        await b.write(time_native, 0x0000_0000_FFFF_FFFF, size=3)
        await b.write(time_clint + 4, 0x1122_3344)
        await b.write(time_native + 1, 0x96, size=0, replicate=True)
        await b.write(cmp_native, 0x9876_5432)
        await b.write(cmp_native + 1, 0xAB, size=0, replicate=True)
        await b.write(cmp_clint + 6, 0x1234, size=1, replicate=True)
        assert seen == {
            (cmp_clint, 0xFF),
            (time_native, 0xFF),
            (time_clint, 0xF0),
            (time_native, 0x02),
            (cmp_native, 0x0F),
            (cmp_native, 0x02),
            (cmp_clint, 0xC0),
        }
    finally:
        monitor.cancel()


@cocotb.test()
async def memory_error_narrow_store(dut: Any) -> None:
    """STATUS clears and IRQ_EN updates require the low byte's strobe."""
    b = Bench(dut)
    await b.reset()
    base = 0x4002_1000
    status, irq_en = base + 4, base + 8
    await b.write(irq_en, 3)
    for _ in range(4 if b.cpu_period else 1):
        await b.step(ecc_ce_valid=1, ecc_ce_count=1, ecc_ue_valid=1)
    await b.step(ecc_ce_valid=0, ecc_ue_valid=0)
    assert await b.read(status) == 3
    assert int(dut.memerr_irq.value)

    for offset, size in ((1, 0), (2, 1)):
        await b.write(status + offset, 3, size=size, replicate=True)
        await b.write(irq_en + offset, 0, size=size, replicate=True)
        assert await b.read(status) == 3
        assert await b.read(irq_en) == 3
        assert int(dut.memerr_irq.value)

    await b.write(status, 1, size=0, replicate=True)
    assert await b.read(status) == 2
    await b.write(irq_en, 1, size=1, replicate=True)
    assert await b.read(irq_en) == 1
    assert not int(dut.memerr_irq.value)
    await b.write(base, 2 << 32, size=3)
    assert await b.read(status) == 0


@cocotb.test()
async def dma_narrow_store(dut: Any) -> None:
    """Legacy DMA configuration keeps unwritten lanes and gates command bits."""
    b = Bench(dut)
    await b.reset()
    base = 0x4002_0000
    for offset in range(8, 0x24, 4):
        addr = base + offset
        await b.write(addr, 0x1234_5678)
        await b.write(addr + 1, 0x9A, size=0, replicate=True)
        assert await b.read(addr) == 0x1234_9A78, hex(addr)
        await b.write(addr + 2, 0xBCDE, size=1, replicate=True)
        assert await b.read(addr) == 0xBCDE_9A78, hex(addr)
        await b.write(addr, 0xA1B2_C3D4, strb=0b0101)
        assert await b.read(addr) == 0xBCB2_9AD4, hex(addr)

    await b.write(base + 1, 1, size=0, replicate=True)
    assert await b.read(base) == 0
    await b.write(base + 0x2A, 1, size=1, replicate=True)
    assert await b.read(base + 0x28) == 2
    assert await b.read(base + 8) == 0xBCB2_9AD4


@cocotb.test()
async def nic_narrow_store(dut: Any) -> None:
    """NIC configuration and interrupt registers honor each writable byte."""
    b = Bench(dut)
    await b.reset()
    base = 0x4003_0000
    # MAC_LO, RX/TX_BASE, RX/TX_COALESCE and TICK.
    for offset, seed, expected in (
        (0x0C, 0x1234_5678, 0x1234_9A78),
        (0x20, 0x8123_4560, 0x8123_9A60),
        (0x30, 0x8123_4560, 0x8123_9A60),
        (0x48, 0x0012_3456, 0x0012_9A56),
        (0x4C, 0x0012_3456, 0x0012_9A56),
        (0x50, 0x1234_5678, 0x1234_9A78),
    ):
        addr = base + offset
        await b.write(addr, seed)
        await b.write(addr + 1, 0x9A, size=0, replicate=True)
        assert await b.read(addr) == expected, hex(offset)
        await b.write(addr, 0xA1B2_C3E0, strb=0b0101)
        merged = (expected & 0xFF00_FF00) | 0x00B2_00E0
        assert await b.read(addr) == merged, hex(offset)
        if offset in (0x48, 0x4C):
            await b.write(addr + 3, 1, size=0, replicate=True)
            assert await b.read(addr) == merged, hex(offset)

    # MAC_HI, RX/TX_TAIL and PAUSE_INTERVAL.
    for offset in (0x10, 0x28, 0x38, 0x138):
        addr = base + offset
        await b.write(addr, 0x1234)
        await b.write(addr + 1, 0x56, size=0, replicate=True)
        assert await b.read(addr) == 0x5634, hex(offset)
        await b.write(addr, 0xABCD_1278, strb=0b0001)
        assert await b.read(addr) == 0x5678, hex(offset)
        for byte_offset, size in ((2, 0), (3, 0), (2, 1)):
            await b.write(addr + byte_offset, 1, size=size, replicate=True)
            assert await b.read(addr) == 0x5678, (hex(offset), byte_offset, size)

    # RX_FIFO_LIMIT and PAUSE_HIGH/LOW_WATER merge before the range check.
    for offset in (0x14, 0x130, 0x134):
        addr = base + offset
        await b.write(addr, 0x134)
        await b.write(addr, 0x78, size=0, replicate=True)
        assert await b.read(addr) == 0x178, hex(offset)
        await b.write(addr, 0xABCD_0279, strb=0b0010)
        assert await b.read(addr) == 0x278, hex(offset)
        for byte_offset, size in ((2, 0), (3, 0), (2, 1)):
            await b.write(addr + byte_offset, 1, size=size, replicate=True)
            assert await b.read(addr) == 0x278, (hex(offset), byte_offset, size)

    # Writes above the implemented bits leave the configuration alone.
    for offset, seed in ((0x1C, 2), (0x24, 8), (0x34, 8), (0x64, 1), (0x6C, 4)):
        await b.write(base + offset, seed)
        before = await b.read(base + offset)
        assert before & seed
        await b.write(base + offset + 2, 1, size=1, replicate=True)
        assert await b.read(base + offset) == before, hex(offset)

    # An invalid RX enable sets DESC_ERR. Use it to check W1C and mask writes.
    ctrl, irq_status, irq_mask = base + 4, base + 0x40, base + 0x44
    await b.write(base + 0x24, 0)
    await b.write(ctrl, 5)
    assert await b.read(ctrl) & 4
    await b.write(ctrl + 2, 1, size=0, replicate=True)
    assert await b.read(ctrl) & 4
    assert await b.read(irq_status) & 0x10
    await b.write(irq_mask, 0x10)
    await b.write(irq_status + 1, 0x10, size=0, replicate=True)
    await b.write(irq_mask + 1, 0, size=0, replicate=True)
    await b.write(base + 0x55, 1, size=0, replicate=True)  # IRQ_MASK_SET
    await b.write(base + 0x59, 0x10, size=0, replicate=True)  # IRQ_MASK_CLR
    assert await b.read(irq_status) & 0x10
    assert await b.read(irq_mask) == 0x10
    await b.write(irq_status, 0x10, size=0, replicate=True)
    assert not (await b.read(irq_status) & 0x10)


@cocotb.test()
async def local_narrow_commands(dut: Any) -> None:
    """UART and MSIP require their data byte, and a FIFO push requires a word."""
    b = Bench(dut)
    await b.reset()
    uart_bytes: list[int] = []
    fifo_words: list[list[int]] = [[], []]

    async def capture_writes() -> None:
        while True:
            await RisingEdge(dut.i_clk)
            if int(dut.o_uart_wr_en.value):
                uart_bytes.append(int(dut.o_uart_wr_data.value))
            if int(dut.o_fifo0_wr_en.value):
                fifo_words[0].append(int(dut.o_fifo0_wr_data.value))
            if int(dut.o_fifo1_wr_en.value):
                fifo_words[1].append(int(dut.o_fifo1_wr_data.value))

    monitor = cocotb.start_soon(capture_writes())
    try:
        for addr, byte in ((0x4000_0000, 0x42), (0x4000_1000, 0x43)):
            await b.write(addr, 0x4141, strb=2)
            await b.write(addr, byte, size=0)
        assert uart_bytes == [0x42, 0x43]

        scratch = 0x4000_101C
        await b.write(scratch, 0xA5)
        await b.write(scratch, 0x0101, strb=2)
        assert await b.read(scratch) == 0xA5
        await b.write(scratch, 0x5A, size=0)
        assert await b.read(scratch) == 0x5A

        for addr in (0x4000_0020, 0x4001_0000):
            await b.write(addr, 0x0101, strb=2)
            assert await b.read(addr) == 0
            await b.write(addr, 1, size=0)
            assert await b.read(addr) == 1
            await b.write(addr, 0)

        for addr in (0x4000_0008, 0x4000_000C):
            await b.write(addr, 0x75, size=0, replicate=True)
            await b.write(addr, 0x9687, size=1, replicate=True)
        await b.write(0x4000_0008, 0x1234_5678_ABCD_EF01, size=3)
        await b.write(0x4000_000C, 0x2345_6789)
        assert fifo_words == [[0xABCD_EF01], [0x2345_6789]]
    finally:
        monitor.cancel()


@cocotb.test()
async def device_windows(dut: Any) -> None:
    """Check lane mapping, wide-register suppression, errors and reset recovery."""
    b = Bench(dut)
    await b.reset()
    nic, dma = 0x40030000, 0x40020000
    assert await b.read(nic) == 0x4E494301
    await b.write(nic + 0xC, 0x12345678)
    assert await b.read(nic + 0xC) == 0x12345678
    await b.write(dma + 8, 0x80100000)
    await b.write(dma + 8, 0x80200000_80300000, 3)
    assert await b.read(dma + 8, 3) == 0x80200000_80100000
    for base, mode, offsets in (
        (nic, 0x6C, (0x70, 0x78)),
        (dma, 0x28, (0x40, 0x48, 0x50)),
    ):
        await b.write(base + mode, 1)
        for off in offsets:
            await b.write(base + off, 0x80400000, 3)
            assert await b.read(base + off, 3) == 0x80400000
            for mask in (0, 1, 15, 16, 128, 240, 254):
                await b.write(base + off, 0x12345678, 3, strb=mask)
                assert await b.read(base + off, 3) == 0x80400000
            await b.write(base + off + 4, 0x87654321)
            assert await b.read(base + off, 3) == 0x80400000
    # Wide Device requests fail at the CPU-facing slave without side effects.
    await b.write(nic + 0x70, 0xFFFFFFFF, 4, status=3)
    assert await b.read(nic + 0x70, 3) == 0x80400000
    await b.read(nic, 4, status=3)
    assert await b.read(0x40001008) != 0
    # Subsystem reset can cancel a slave while the CPU-facing AXI stays up.
    for addr in (dma + 0x18, nic + 0x44):
        reset_read_values = set()
        for delay in range(7):
            await b.write(addr, 1, reset_delay=delay)
            for _ in range(5):
                await b.step(rst=0)
            assert await b.read(addr) == 0
            await b.write(addr, 1)
            assert await b.read(addr) == 1
            expected = (
                cocotb.start_soon(b.expected_reset_read(1)) if b.cpu_period else None
            )
            value = await b.read(addr, reset_delay=delay)
            reset_read_values.add(value)
            assert value == (
                await expected if expected is not None else int(delay >= 4)
            )
            for _ in range(5):
                await b.step(rst=0)
            assert await b.read(addr) == 0
            assert await b.read(nic) == 0x4E494301
        assert reset_read_values == {0, 1}
        await b.write(addr, 1, reset_after_response=True)
        for _ in range(5):
            await b.step(rst=0)
        assert await b.read(addr) == 0
        await b.write(addr, 1)
        assert await b.read(addr, reset_after_response=True) == 1
        for _ in range(5):
            await b.step(rst=0)
        assert await b.read(addr) == 0


@cocotb.test()
async def fabric_reset(dut: Any) -> None:
    """Discard partial register transactions and held responses on fabric reset."""
    b = Bench(dut)
    await b.reset()
    for addr in (0x40020018, 0x40030044):
        for write in (False, True):
            for phase in ("address", "register", "response"):
                await b.write(addr, 1)

                async def reset_at_register() -> None:
                    for _ in range(100):
                        await FallingEdge(dut.i_clk)
                        await Timer(1, unit="ps")
                        valid = dut.reg_axil_awvalid if write else dut.reg_axil_arvalid
                        if int(valid.value):
                            b.set_fabric_reset(1)
                            return
                    raise AssertionError(
                        "Register request did not reach the reset point"
                    )

                reset_task = (
                    cocotb.start_soon(reset_at_register())
                    if phase == "register"
                    else None
                )
                await b.address("aw" if write else "ar", addr, 2)
                if write and phase != "address":
                    lane = addr & (b.bus_bytes - 1)
                    for _ in range(100):
                        sample = await b.step(
                            axi_wvalid=1,
                            axi_wdata=2 << (8 * lane),
                            axi_wstrb=15 << lane,
                        )
                        if sample["wready"]:
                            dut.i_axi_wvalid.value = 0
                            break
                    else:
                        raise AssertionError("Register W did not reach the reset point")
                if phase == "register":
                    assert reset_task is not None
                    for _ in range(100):
                        if reset_task.done():
                            await reset_task
                            break
                        await b.step()
                    else:
                        raise AssertionError("Register reset point timed out")
                elif phase == "response":
                    for _ in range(100):
                        sample = await b.step()
                        if sample["bvalid" if write else "rvalid"]:
                            break
                    else:
                        raise AssertionError(
                            "Register response did not reach the reset point"
                        )
                b.set_fabric_reset(1)
                for _ in range(20):
                    await b.step()
                b.set_fabric_reset(0)
                for _ in range(40):
                    sample = await b.step(axi_bready=1, axi_rready=1)
                    assert not sample["bvalid"] and not sample["rvalid"]
                await b.step(axi_bready=0, axi_rready=0)
                await b.write(addr, 3)
                assert await b.read(addr) == 3
                assert await b.read(0x40030000) == 0x4E494301


@cocotb.test()
async def nic_access_guard(dut: Any) -> None:
    """Detect NIC loads and stores when the MAC clocks are absent."""
    b = Bench(dut)
    await b.reset()

    async def expect_access() -> None:
        try:
            await fail_on_nic_access(dut.nic_access_q)
        except AssertionError as exc:
            assert "accessed the NIC's registers" in str(exc)
        else:
            raise AssertionError("NIC access did not fail the guard")

    for _ in range(5):
        await b.step(axi_araddr=0x40030000, axi_awaddr=0x4003000C)
        assert not dut.nic_access_q.value

    for write, size in ((False, 2), (True, 0), (True, 2), (True, 3)):
        await b.read(0x40001008)
        guard = cocotb.start_soon(expect_access())
        try:
            if write:
                await b.write(0x40030070, 1, size)
            else:
                await b.read(0x40030000)
            await with_timeout(guard, 100, "ns")
        finally:
            guard.cancel()


@cocotb.test()
async def pbmt_alias_transfers(dut: Any) -> None:
    """Alias lanes and errors cross the coherent port with the real address."""
    b = Bench(dut)
    await b.reset()
    memory: dict[int, int] = {}
    requests: list[tuple[int, int, int]] = []
    inject_error = False

    async def serve() -> None:
        pending: list[tuple[int, int, int, int]] = []
        cycle = 0
        while True:
            # The coherent port is on the CPU side of the DMA clock crossing.
            await FallingEdge(b.clock)
            cycle += 1
            dut.i_coherent_req_ready.value = int(cycle % 5 != 0)
            dut.i_coherent_resp_valid.value = 0
            if pending and pending[0][0] <= cycle:
                _, ident, data, error = pending.pop(0)
                dut.i_coherent_resp_id.value = ident
                dut.i_coherent_resp_rdata.value = data
                dut.i_coherent_resp_error.value = error
                dut.i_coherent_resp_valid.value = 1
            await RisingEdge(b.clock)
            if int(dut.o_coherent_req_valid.value) and int(
                dut.i_coherent_req_ready.value
            ):
                address = int(dut.o_coherent_req_addr.value)
                write = int(dut.o_coherent_req_write.value)
                strobe = int(dut.o_coherent_req_wstrb.value) if write else 0
                requests.append((write, address, strobe))
                assert address & 31 == 0
                assert 0x80000000 <= address < 0xC0000000
                if 0x81100000 <= address < 0x81101000:
                    assert int(dut.o_coherent_req_non_alloc.value)
                if write and not inject_error:
                    data = int(dut.o_coherent_req_wdata.value)
                    for lane in range(32):
                        if strobe & (1 << lane):
                            memory[address + lane] = (data >> (8 * lane)) & 255
                result = sum(
                    memory.get(address + lane, 0) << (8 * lane) for lane in range(32)
                )
                pending.append(
                    (
                        cycle + 3,
                        int(dut.o_coherent_req_id.value),
                        result,
                        int(inject_error),
                    )
                )

    responder = cocotb.start_soon(serve())
    for size in range(4):
        for offset in range(0, 64, 1 << size):
            address = 0xC1100000 + offset
            data = (0xCAFE9876543210AB ^ offset) & ((1 << (8 << size)) - 1)
            before = len(requests)
            await b.write(address, data, size=size)
            assert len(requests) == before + 1
            write, real, strobe = requests[-1]
            assert write == 1 and real == ((address & ~0x40000000) & ~31)
            assert strobe == ((1 << (1 << size)) - 1) << (address & 31)
            assert await b.read(address, size=size) == data
            assert len(requests) == before + 2
    inject_error = True
    await b.read(0xC1100000, size=3, status=2)
    await b.write(0xC1100000, 0xBAD, size=3, status=2)
    inject_error = False
    await b.write(0xC1100000, 0x123456, size=3)
    assert await b.read(0xC1100000, size=3) == 0x123456
    # The DMA engine and alias master share the mux and response-ID space.
    # Its bursts must complete while the hart keeps issuing alias transfers.
    src, dst, length = 0x82200000, 0x82300000, 256
    for offset in range(length):
        memory[src + offset] = (offset * 17 + 3) & 255
    dma = 0x40020000
    start = len(requests)
    for offset, value in ((8, src), (12, dst), (16, length), (20, 8), (0, 1)):
        await b.write(dma + offset, value)
    for value in range(32):
        await b.write(0xC1100018, value, size=3)
        assert await b.read(0xC1100018, size=3) == value
    assert any(src <= address < src + length for _, address, _ in requests[start:])
    assert any(dst <= address < dst + length for _, address, _ in requests[start:])
    for _ in range(100):
        status = await b.read(dma)
        if status & 1 == 0:
            assert status & 7 == 2
            break
    else:
        raise AssertionError("DMA did not complete beside alias traffic")
    assert [memory.get(dst + i) for i in range(length)] == [
        memory[src + i] for i in range(length)
    ]
    responder.cancel()


@cocotb.test()
async def pbmt_alias_core_reset(dut: Any) -> None:
    """Abort an alias wait on core reset while the local AXI bus stays live."""
    b = Bench(dut)
    await b.reset()

    async def reset_alias() -> None:
        for _ in range(200):
            await FallingEdge(dut.i_clk)
            if int(dut.local_state_q.value) == 6:
                break
        else:
            raise AssertionError("Alias request did not reach the coherent port")
        await b.pulse_reset(12, False)

    # The coherent port holds the transfer; only its reset can end this wait.
    dut.i_coherent_req_ready.value = 0
    if b.cpu_period:
        reset = cocotb.start_soon(reset_alias())
        assert await b.read(0xC1100018, size=3) == 0
        await reset
        reset = cocotb.start_soon(reset_alias())
        await b.write(0xC1100018, 0xCAFEBABE, size=3)
        await reset
    else:
        assert await b.read(0xC1100018, size=3, reset_delay=12) == 0
        await b.write(0xC1100018, 0xCAFEBABE, size=3, reset_delay=12)
    # A completed abort must leave the local bus able to serve another slave.
    await b.write(0x1000, 0x1122334455667788, size=3)
    assert await b.read(0x1000, size=3) == 0x1122334455667788


@cocotb.test()
async def pbmt_alias_accepted_reset_and_recovery(dut: Any) -> None:
    """Reset an accepted coherent transfer, then reuse the alias for read/write."""
    b = Bench(dut)
    await b.reset()
    for write in (False, True):
        requests: list[tuple[int, int, int]] = []
        replies: list[int] = []
        memory: dict[int, int] = {}
        reply_enabled = False

        async def serve() -> None:
            pending: list[tuple[int, int, int]] = []
            cycle = 0
            while True:
                await FallingEdge(b.clock)
                cycle += 1
                dut.i_coherent_req_ready.value = 1
                dut.i_coherent_resp_valid.value = 0
                if int(dut.o_cpu_rst.value):
                    # The home and its ingress reset with the core. An old
                    # completion cannot survive that reset and reuse its tag.
                    pending.clear()
                elif reply_enabled and pending and pending[0][0] <= cycle:
                    _, ident, value = pending.pop(0)
                    dut.i_coherent_resp_id.value = ident
                    dut.i_coherent_resp_rdata.value = value
                    dut.i_coherent_resp_error.value = 0
                    dut.i_coherent_resp_valid.value = 1
                    replies.append(ident)
                await RisingEdge(b.clock)
                if int(dut.o_coherent_req_valid.value) and int(
                    dut.i_coherent_req_ready.value
                ):
                    address = int(dut.o_coherent_req_addr.value)
                    is_write = int(dut.o_coherent_req_write.value)
                    ident = int(dut.o_coherent_req_id.value)
                    requests.append((is_write, address, ident))
                    assert address == 0x81100000
                    if is_write:
                        data = int(dut.o_coherent_req_wdata.value)
                        strobe = int(dut.o_coherent_req_wstrb.value)
                        assert strobe == 0xFF << 24
                        for lane in range(32):
                            if strobe & (1 << lane):
                                memory[address + lane] = (data >> (8 * lane)) & 255
                    value = sum(
                        memory.get(address + lane, 0) << (8 * lane)
                        for lane in range(32)
                    )
                    pending.append((cycle + 3, ident, value))

        responder = cocotb.start_soon(serve())
        try:
            await b.address("aw" if write else "ar", 0xC1100018, 3)
            if write:
                lane = 0x18 & (b.bus_bytes - 1)
                for _ in range(50):
                    sample = await b.step(
                        axi_wvalid=1,
                        axi_wdata=0xBAD << (8 * lane),
                        axi_wstrb=0xFF << lane,
                    )
                    if sample["wready"]:
                        dut.i_axi_wvalid.value = 0
                        break
                else:
                    raise AssertionError("Alias write data was not accepted")
            for _ in range(200):
                if requests:
                    break
                await b.step()
            else:
                raise AssertionError("Alias transfer did not enter the coherent home")
            assert len(requests) == 1 and requests[0][0] == write
            assert int(dut.local_state_q.value) == 6
            assert not replies
            # Unlike the earlier reset case, READY has accepted the request.
            # Keep its response withheld while the core and home reset; the
            # CPU-facing AXI bus remains live and receives the registered abort.
            for _ in range(20):
                await b.step(rst=1)
            await b.step(rst=0)
            sample = await b.response("b" if write else "r", 0, None, False)
            if not write:
                assert sample["rdata"] == 0
            assert not replies and len(requests) == 1
            assert not int(dut.o_cpu_rst.value)
            reply_enabled = True
            await b.write(0xC1100018, 0x123456789ABCDEF0, size=3)
            assert await b.read(0xC1100018, size=3) == 0x123456789ABCDEF0
            assert len(requests) == 3 and len(replies) == 2
            dut._log.info(
                "PBMT_ACCEPTED_RESET write=%s accepted=%d replies=%d recovery=PASS",
                write,
                len(requests),
                len(replies),
            )
        finally:
            responder.cancel()


@cocotb.test(skip=bool(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS")))
async def timer_alias_atomic_rollover(dut: Any) -> None:
    """Place a carry inside held R and B responses on the common clock."""
    b = Bench(dut)
    await b.reset()
    timer = TimerModel()
    stalls: dict[str, list[int]] = {"r": [], "b": []}

    async def monitor() -> None:
        while True:
            await RisingEdge(dut.i_clk)
            edge = len(timer.history)
            if int(dut.o_axi_rvalid.value) and not int(dut.i_axi_rready.value):
                stalls["r"].append(edge)
            if int(dut.o_axi_bvalid.value) and not int(dut.i_axi_bready.value):
                stalls["b"].append(edge)
            # A single application pulse per accepted store, even while B
            # is held. Also check the selected halves and resulting state.
            store = timer.pending
            addr = int(dut.data_memory_address_registered.value)
            strobes = int(dut.data_memory_byte_write_enable_registered.value)
            expected_strobes = 0
            if store and store.addr & ~7 in MTIME:
                expected_strobes = ((1 << (1 << store.size)) - 1) << (store.addr & 7)
            assert (strobes if addr & ~7 in MTIME else 0) == expected_strobes
            assert int(dut.mtimecmp_write_pulse.value) == bool(
                store and store.addr & ~7 in MTIMECMP
            )
            timer.sample(dut)

    async def write(addr: int, value: int, size: int = 3) -> int:
        count = len(timer.stores)
        stalls["b"].clear()
        await b.write(addr, value, size)
        assert len(timer.stores) == count + 1
        assert timer.stores[-1][1:] == (addr, size, value)
        # The local request stages the write for the following edge.
        return timer.stores[-1].edge + 1

    async def read(addr: int, size: int = 3) -> int:
        count = len(timer.loads)
        stalls["r"].clear()
        result = await b.read(addr, size)
        assert len(timer.loads) == count + 1
        assert timer.loads[-1][1:] == (addr, size, result)
        return result

    def cover_carry(channel: str) -> None:
        held = stalls[channel]
        carries = [
            edge
            for edge in held
            if edge + 1 in held
            and timer.history[edge][0] & MASK32 == MASK32
            and timer.history[edge + 1][0] == timer.history[edge][0] + 1
        ]
        assert len(carries) == 1, (
            f"undecided: no carry during stalled {channel} at {held}"
        )
        cocotb.log.info(
            "Carry at edge %d while %s held over %s", carries[0], channel, held
        )

    task = cocotb.start_soon(monitor())
    try:
        # Measure the bus latency with the same sequence used below.
        # The first post-write sample is one edge after application.
        high = 0x91234567
        seed = (high << 32) | MASK32
        first = await write(MTIME[0], 0)
        second = await write(MTIME[1], 0)
        await read(MTIME[0])
        b_delay = stalls["b"][1] - (second + 1)
        r_delay = stalls["r"][1] - (second + 1)
        half_delay = second - (first + 1)

        for source, target in (MTIME, MTIME[::-1]):
            await write(source, seed - b_delay)
            cover_carry("b")
            await write(source, seed - r_delay)
            snapshot = await read(target)
            cover_carry("r")
            capture = timer.loads[-1].edge
            assert snapshot == timer.history[capture][0]
            assert snapshot >> 32 == high and timer.time >> 32 == high + 1

            for offset, value in ((4, 0xABCDEF12), (0, 0x87654321)):
                await write(source, seed - half_delay)
                update = await write(target + offset, value, 2)
                assert timer.history[update][0] == seed, (
                    "undecided: missed carry boundary"
                )
                expected = ((value << 32) | MASK32) if offset else (high << 32) | value
                assert timer.history[update + 1][0] == expected
                await read(source)

            # Force a carry between the two high-word reads, then retry
            # without a rewrite. Matching highs bracket the low sample.
            await write(source, seed - r_delay)
            for attempt in range(2):
                before = await read(target + 4, 2)
                low = await read(target, 2)
                middle = timer.loads[-1].edge
                after = await read(target + 4, 2)
                if before == after:
                    assert attempt == 1, "undecided: first pair of highs matched"
                    assert (after << 32) | low == timer.history[middle][0]
                    break
            else:
                raise AssertionError("high/low/high retry never stabilized")

        for source, target in (MTIMECMP, MTIMECMP[::-1]):
            for order in ((0, 4), (4, 0)):
                await write(source, 0x0123456789ABCDEF)
                await read(target)
                for offset in order:
                    await write(
                        source + offset, 0xABCDEF12 if offset else 0x87654321, 2
                    )
                    await read(target + offset, 2)
                    await read(target)
        cocotb.log.info(
            "Checked %d edges, %d stores and %d captures",
            len(timer.history),
            len(timer.stores),
            len(timer.loads),
        )
    finally:
        task.cancel()
