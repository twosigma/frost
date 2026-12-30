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

"""Exercise local registers and Debug-Mode BRAM stores through the SoC AXI port."""

from collections.abc import Awaitable, Callable
from functools import partial
from itertools import product
from math import ceil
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
from cocotb_tests.debug.jtag_dtm import (
    DM_DMCONTROL,
    DMCONTROL_DMACTIVE,
    DMCONTROL_NDMRESET,
    DebugModule,
    Dtm,
    JtagDriver,
)

from cocotb_tests.test_real_program import fail_on_nic_access
from config import RVY


class Bench:
    """Drive one CPU-side AXI transaction at a time."""

    def __init__(self, dut: Any) -> None:
        """Bind the public SoC interface."""
        self.dut = dut
        self.bus_bytes = len(dut.i_axi_wstrb)
        self.cpu_period = int(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS", "0"))
        self.clock = dut.i_cpu_clk if self.cpu_period else dut.i_clk
        self.period = self.cpu_period or 10000
        self.soc_period = 3000 if self.cpu_period else self.period

    def soc_steps(self, cycles: int) -> int:
        """Allow at least this many edges of both clocks when stepping the CPU."""
        return max(cycles, ceil(cycles * self.soc_period / self.period))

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
        reset_inputs = {"i_rst", "i_ddr_axi_rst", "i_power_on_rst"}
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = Immediate(int(signal._name in reset_inputs))
        if RVY:
            cocotb.start_soon(self.short_sweeps())
        await ReadWrite()
        if self.cpu_period:
            Clock(self.dut.i_clk, self.soc_period, unit="ps").start()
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

    def set_debug_mode(self, value: int) -> None:
        """Drive i_debug_mode on the SoC debug interface."""
        self.dut.i_debug_mode.value = value

    async def short_sweeps(self) -> None:
        """RVY: cut each sweep of the BRAM window's tags to its last row.

        The local bus accepts nothing during the sweep that follows a CPU reset,
        a row of tags a cycle, which is longer than this bench waits for a
        handshake or a response. Nothing here stores a tag.
        """
        tags = self.dut.gen_bram_window_tags.bram_tags
        last = (1 << len(tags.sweep_q)) - 1
        while True:
            await RisingEdge(tags.sweeping_q)
            tags.sweep_q.value = last

    async def address(
        self,
        channel: str,
        addr: int,
        size: int,
        prot: int = 0,
        user: int = 0,
    ) -> None:
        """Send one address and wait for its handshake."""
        extra: dict[str, int] = {f"axi_{channel}prot": prot}
        if channel == "aw":
            extra["axi_awuser"] = user
        for _ in range(50):
            s = await self.step(
                **{
                    f"axi_{channel}valid": 1,
                    f"axi_{channel}addr": addr,
                    f"axi_{channel}size": size,
                    **extra,
                }
            )
            if s[f"{channel}ready"]:
                getattr(self.dut, f"i_axi_{channel}valid").value = 0
                if channel == "aw":
                    self.dut.i_axi_awuser.value = 0
                getattr(self.dut, f"i_axi_{channel}prot").value = 0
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
        awuser: int = 0,
        debug_mode: int | None = None,
    ) -> None:
        """Complete a write, holding B and optionally resetting its slave."""
        if debug_mode is not None:
            self.set_debug_mode(debug_mode)
        await self.address("aw", addr, size, user=awuser)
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
        await self.response(
            "b", status, reset_delay, reset_after_response, mirror=debug_mode == 1
        )

    async def read(
        self,
        addr: int,
        size: int = 2,
        status: int = 0,
        reset_delay: int | None = None,
        reset_after_response: bool = False,
        prot: int = 0,
    ) -> int:
        """Read a register pair and hold the response under CPU backpressure."""
        await self.address("ar", addr, size, prot=prot)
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
            # The split-clock reset reaches rst_core three edges after i_rst.
            # Count from the staged request, one state before AXI4-Lite, so
            # that the shortest delays cancel the access.
            for _ in range(100):
                await FallingEdge(self.dut.i_clk)
                if int(self.dut.local_state_q.value) == 4:
                    break
            else:
                raise AssertionError("Register request did not reach the local port")
        for _ in range(delay if wait_for_register else delay + 1):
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
        *,
        mirror: bool = False,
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

        # A mirrored store waits for the SoC's divided programming clock.
        for _ in range(self.soc_steps(100) if mirror else 100):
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
    """Check timer updates, triage, CPU snapshots and the registered MTIP."""
    b = Bench(dut)
    await b.reset()
    time_native, time_clint = 0x4000_0010, 0x4001_BFF8
    cmp_native, cmp_clint = 0x4000_0018, 0x4001_4000
    seen: set[tuple[int, int]] = set()
    samples: dict[int, int] = {}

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
            if b.cpu_period:
                samples[expected_time] = len(samples)
            else:
                assert int(dut.o_cpu_mtime.value) == expected_time

    async def check_snapshots() -> None:
        # Source time may jump in either direction. The asynchronous
        # mailbox may omit ticks but must deliver whole samples in order.
        last = -1
        while True:
            await RisingEdge(b.clock)
            await ReadOnly()
            snapshot = int(dut.o_cpu_mtime.value)
            assert snapshot in samples, hex(snapshot)
            assert samples[snapshot] >= last, (last, hex(snapshot))
            last = samples[snapshot]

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

        # Alternate rewrites across the sign bit with distinct high and
        # low words. A torn time fails even if it lasts just one CPU tick.
        await b.write(cmp_native, 1 << 63, size=3)
        snapshots = cocotb.start_soon(check_snapshots()) if b.cpu_period else None
        try:
            for addr, value in (
                (time_clint, 0x1234_5678_7654_3210),
                (time_native, 0xFEDC_BA98_0123_4567),
                (time_clint, 0x4321_9876_7654_BA98),
                (time_native, 0x8000_0000_FFFF_FFC0),
            ):
                await b.write(addr, value, size=3)
                # Allow both the snapshot and the independent interrupt
                # synchronizer to converge. They need not arrive together.
                for _ in range(b.soc_steps(32)):
                    await b.step()
                observed = int(dut.o_cpu_mtime.value)
                assert value <= observed <= int(dut.mtime.value), hex(observed)
                assert bool(int(dut.o_cpu_interrupts.value) & 2) == (value >= 1 << 63)
        finally:
            if snapshots is not None:
                snapshots.cancel()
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
async def aplic_access_shape_write(dut: Any) -> None:
    """APLIC writes require an aligned word even with four byte strobes."""
    b = Bench(dut)
    await b.reset()
    domaincfg = 0x4400_0000
    sourcecfg1 = domaincfg + 4

    # A sparse doubleword can strobe either word of the register pair.
    await b.write(domaincfg, 0x100, size=3, strb=0x0F)
    await b.write(domaincfg, 1 << 32, size=3, strb=0xF0)
    # Wrong-lane, partial-strobe, and unaligned word writes are ignored.
    await b.write(domaincfg, 0x100, size=2, strb=0xF0)
    await b.write(domaincfg, 0x100, size=2, strb=0x07)
    await b.address("aw", domaincfg + 1, size=2)
    for _ in range(50):
        s = await b.step(axi_wvalid=1, axi_wdata=0x100, axi_wstrb=0x0F)
        if s["wready"]:
            b.dut.i_axi_wvalid.value = 0
            break
    else:
        raise AssertionError("CPU AXI W timed out")
    await b.response("b", 0, None, False)
    assert (await b.read(domaincfg), await b.read(sourcecfg1)) == (0x8000_0000, 0)

    await b.write(domaincfg, 0x100)
    await b.write(sourcecfg1, 1)
    assert (await b.read(domaincfg), await b.read(sourcecfg1)) == (0x8000_0100, 1)


@cocotb.test()
async def aplic_access_shape_read(dut: Any) -> None:
    """Leave the source pending on partial or unaligned reads of claimi."""
    b = Bench(dut)
    await b.reset()
    base = 0x4400_0000
    claimi = base + 0x401C
    await b.write(base, 0x100)  # Enable the domain in direct mode.
    await b.write(base + 4, 1)  # Detach source 1 from its wire.
    await b.write(base + 0x1EDC, 1)  # Enable source 1.
    await b.write(base + 0x1CDC, 1)  # Set source 1 pending.
    assert await b.read(claimi - 4) == 0x0001_0001  # topi does not claim.
    assert await b.read(claimi - 4, size=3) == 0
    assert await b.read(claimi, size=1) == 0
    unaligned = await b.read(claimi + 1)
    aligned = await b.read(claimi)
    assert (unaligned, aligned) == (0, 0x0001_0001)
    assert await b.read(claimi) == 0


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
    """Check UART, FIFO and MSIP strobes and the single pending bit at both aliases."""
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

        native, clint = 0x4000_0020, 0x4001_0000
        for addr, other in ((native, clint), (clint, native)):
            await b.write(addr, 0x0101, strb=2)
            assert await b.read(addr) == 0
            await b.write(addr, 1, size=0)
            assert await b.read(addr) == 1

            # Use all four strobes. Bits 31:1 must read zero, including
            # through the other window, and only bit 0 drives the hart.
            for word in (0xFFFF_FFFE, 0xFFFF_FFFF, 0):
                await b.write(addr, word)
                pending = word & 1
                assert await b.read(other) == pending, (hex(addr), hex(word))
                # MSIP is bit 0 in the packed CPU interrupt port. Allow
                # for synchronization when the CPU has a different clock.
                for _ in range(16):
                    await b.step()
                    if int(dut.o_cpu_interrupts.value) & 1 == pending:
                        break
                else:
                    raise AssertionError(f"MSIP from {addr:#x} did not reach {pending}")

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


async def _run_debug_gap_bresp_case(
    dut: Any, *, debug: bool, apply_reset: bool
) -> None:
    """Write to SoC map gap 0x4003_1000 and check single stalled BRESP across reset."""
    b = Bench(dut)
    await b.reset()

    async def drive_div4() -> None:
        level = 0
        dut.i_clk_div4.value = Immediate(0)
        while True:
            await RisingEdge(dut.i_clk)
            await RisingEdge(dut.i_clk)
            level ^= 1
            dut.i_clk_div4.value = level

    div4_task = cocotb.start_soon(drive_div4())
    for _ in range(20):
        await b.step(power_on_rst=1, rst=1, ddr_axi_rst=1)
    # Allow the five-stage reset pairs and their handshakes to release.
    for _ in range(b.soc_steps(40)):
        await b.step(power_on_rst=0, rst=0, ddr_axi_rst=0)

    assert not int(dut.i_instr_mem_en.value)
    assert not int(dut.power_on_rst_div4.value) and not int(dut.rst_div4.value)
    assert not int(dut.local_state_q.value)
    assert not int(dut.reg_axil_awvalid.value) and not int(dut.slice_req_valid.value)

    saw_state4 = False
    saw_state1 = False
    saw_state2 = False
    soc_done = False

    async def watch_soc() -> None:
        nonlocal saw_state4, saw_state1, saw_state2, soc_done
        in_state2 = False
        for _ in range(200):
            await RisingEdge(dut.i_clk)
            assert not int(dut.soc_axi_rst.value) and not int(dut.i_ddr_axi_rst.value)
            assert not int(dut.reg_axil_awvalid.value)
            assert not int(dut.reg_axil_wvalid.value)
            assert not int(dut.reg_axil_arvalid.value)
            assert not int(dut.slice_req_mirror.value)
            assert not int(dut.mirror_hold_valid_q.value)
            assert not int(dut.slice_imem_we.value) and not int(dut.slice_dmem_we.value)
            state_pre = int(dut.local_state_q.value)
            fire_pre = int(dut.local_fire.value)
            addr_pre = int(dut.local_addr.value)
            write_pre = int(dut.local_write.value)
            ok_pre = int(dut.local_ok.value)
            dbg_pre = int(dut.local_debug_q.value)

            await Timer(1, unit="ps")
            assert not int(dut.reg_axil_awvalid.value)
            assert not int(dut.reg_axil_wvalid.value)
            assert not int(dut.reg_axil_arvalid.value)
            assert not int(dut.slice_req_mirror.value)
            assert not int(dut.mirror_hold_valid_q.value)
            assert not int(dut.slice_imem_we.value) and not int(dut.slice_dmem_we.value)
            state_post = int(dut.local_state_q.value)

            # With a split clock, debug_soc_rst follows i_rst by two edges.
            # Start one state early so that it overlaps the response.
            if apply_reset and b.cpu_period and state_post == 4:
                dut.i_rst.value = 1

            if fire_pre:
                assert state_pre == 4 and addr_pre == 0x40031000 and write_pre
                assert not ok_pre
                assert dbg_pre == int(debug)
                assert state_post == 1 and int(dut.local_resp_status.value) == 3
                saw_state4 = True
                saw_state1 = True
                if apply_reset:
                    dut.i_rst.value = 1
                    assert not int(dut.i_ddr_axi_rst.value)
                continue

            if saw_state1 and state_pre == 1 and state_post == 2:
                saw_state2 = True
                in_state2 = True
                if apply_reset:
                    assert int(dut.debug_soc_rst.value)
                    assert not int(dut.i_ddr_axi_rst.value)
                else:
                    assert not int(dut.debug_soc_rst.value)
                    assert not int(dut.local_mirror_aborted_q.value)
            elif in_state2 and state_post != 2:
                assert state_post in (0, 3)
                in_state2 = False
                if apply_reset:
                    assert int(dut.debug_soc_rst.value)
                    dut.i_rst.value = 0
                soc_done = True
                if not apply_reset or (
                    not int(dut.rst_core.value) and not int(dut.debug_soc_rst.value)
                ):
                    return
            elif (
                soc_done
                and not int(dut.rst_core.value)
                and not int(dut.debug_soc_rst.value)
            ):
                return
        raise AssertionError(
            f"SoC gap write FSM did not finish (s4={saw_state4}, s1={saw_state1}, s2={saw_state2}, done={soc_done}, state={int(dut.local_state_q.value)})"
        )

    watcher = cocotb.start_soon(watch_soc())
    try:
        for _ in range(50):
            s = await b.step(
                axi_awvalid=1,
                axi_awid=32,
                axi_awaddr=0x40031000,
                axi_awsize=2,
                axi_awburst=1,
                axi_awlen=0,
                axi_bready=0,
                debug_mode=int(debug),
            )
            if s["awready"]:
                dut.i_axi_awvalid.value = 0
                dut.i_debug_mode.value = 0
                break
        else:
            raise AssertionError("Debug gap AW timed out")

        for _ in range(50):
            s = await b.step(
                axi_wvalid=1,
                axi_wdata=0xDEADBEEF,
                axi_wstrb=0xF,
                axi_wlast=1,
                axi_bready=0,
            )
            if s["wready"]:
                dut.i_axi_wvalid.value = 0
                break
        else:
            raise AssertionError("Debug gap W timed out")

        bresp: int | None = None
        for _ in range(100):
            s = await b.step(axi_bready=0)
            if s["bvalid"]:
                assert s["bid"] == 32
                bresp = s["bresp"]
                break
        else:
            raise AssertionError("No B reply for SoC gap write")

        # Keep B backpressured for three cycles and check stable BID/BRESP, then accept.
        for _ in range(3):
            s = await b.step(axi_bready=0)
            assert s["bvalid"] and s["bid"] == 32 and s["bresp"] == bresp
        s = await b.step(axi_bready=1)
        assert s["bvalid"] and s["bid"] == 32 and s["bresp"] == bresp
        for _ in range(6):
            s = await b.step(axi_bready=0)
            assert not s["bvalid"]

        await watcher
        assert saw_state4 and saw_state1 and saw_state2 and soc_done
        assert not int(dut.rst_core.value) and not int(dut.local_state_q.value)
        assert bresp == 3, (
            f"Expected DECERR (3) for gap write "
            f"(debug={debug}, reset={apply_reset}, async={bool(b.cpu_period)}), "
            f"got BRESP={bresp}"
        )
    finally:
        dut.i_rst.value = 0
        dut.i_debug_mode.value = 0
        watcher.cancel()
        div4_task.cancel()


@cocotb.test()
async def debug_gap_bresp_no_reset_control(dut: Any) -> None:
    """Debug write to SoC gap 0x4003_1000 without reset must return DECERR (3)."""
    await _run_debug_gap_bresp_case(dut, debug=True, apply_reset=False)


@cocotb.test()
async def debug_gap_bresp_tag_clear_control(dut: Any) -> None:
    """Non-debug write to SoC gap 0x4003_1000 across state 1/2 reset must return DECERR (3)."""
    await _run_debug_gap_bresp_case(dut, debug=False, apply_reset=True)


@cocotb.test()
async def debug_gap_bresp_during_core_reset(dut: Any) -> None:
    """Debug write to SoC gap 0x4003_1000 latched DECERR must stay DECERR across state 1/2 reset."""
    await _run_debug_gap_bresp_case(dut, debug=True, apply_reset=True)


async def _drive_div4(dut: Any) -> None:
    """Toggle i_clk_div4 every second rising edge of i_clk."""
    level = 0
    edges = 0
    while True:
        await RisingEdge(dut.i_clk)
        edges += 1
        if edges % 2 == 0:
            level ^= 1
            dut.i_clk_div4.value = level


async def _run_with_soc_clock(b: Bench, coro: Any) -> Any:
    """Pump b.step() while awaiting a JTAG coroutine."""
    stop = False

    async def pump() -> None:
        while not stop:
            await b.step()

    task = cocotb.start_soon(pump())
    try:
        return await coro
    finally:
        stop = True
        await task


async def _reset_with_writer(b: Bench) -> None:
    """Clock both sides of the slice writer through reset and release."""
    await b.reset()
    for _ in range(12):
        await b.step(rst=1, power_on_rst=1)
    for _ in range(16):
        await b.step(rst=0, power_on_rst=0)


@cocotb.test(skip=bool(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS")))
async def debug_store_stalled_aw(dut: Any) -> None:
    """Each store keeps its Debug-Mode bit from the first AWVALID cycle."""
    b = Bench(dut)
    div4_task = cocotb.start_soon(_drive_div4(dut))
    monitor_task: Any = None
    first, second = 0x1E040, 0x1E080
    writer = dut.u_slice_writer
    mirror_pushes = 0

    async def count_mirror_pushes() -> None:
        nonlocal mirror_pushes
        while True:
            await FallingEdge(dut.i_clk)
            await ReadOnly()
            if (
                int(writer.i_req_valid.value)
                and int(writer.o_req_ready.value)
                and int(writer.i_req_mirror.value)
            ):
                mirror_pushes += 1

    try:
        await _reset_with_writer(b)
        # Leave the CPU's AWUSER at zero throughout, as in cpu_axi_master.
        await b.write(first, 1, debug_mode=1)
        await b.write(second, 1, debug_mode=1)
        monitor_task = cocotb.start_soon(count_mirror_pushes())
        for stalled_debug_mode, first_data, second_data in ((0, 2, 3), (1, 4, 5)):
            pushes_before = mirror_pushes
            b.set_debug_mode(0)
            await b.address("aw", first, size=2)
            # The first store holds the AW slot while the second asserts AWVALID.
            sample = await b.step(
                debug_mode=stalled_debug_mode,
                axi_awvalid=1,
                axi_awaddr=second,
                axi_awsize=2,
            )
            assert not sample["awready"]
            # Toggle Debug Mode with AW still stalled. W releases the AW slot
            # on this edge so the second address can handshake on the next.
            sample = await b.step(
                debug_mode=1 - stalled_debug_mode,
                axi_wvalid=1,
                axi_wdata=first_data,
                axi_wstrb=0xF,
            )
            assert not sample["awready"] and sample["wready"]
            assert int(dut.aw_debug_hold_q.value) == 1
            assert int(dut.aw_debug_q.value) == stalled_debug_mode
            sample = await b.step(axi_wvalid=0)
            assert sample["awready"]
            dut.i_axi_awvalid.value = 0
            await b.response("b", 0, None, False)
            sample = await b.step(axi_wvalid=1, axi_wdata=second_data, axi_wstrb=0xF)
            assert sample["wready"]
            dut.i_axi_wvalid.value = 0
            await b.response("b", 0, None, False)
            assert await b.read(first) == first_data
            assert await b.read(first, prot=4) == 1
            assert await b.read(second) == second_data
            assert await b.read(second, prot=4) == (
                second_data if stalled_debug_mode else 1
            )
            assert mirror_pushes - pushes_before == stalled_debug_mode
    finally:
        b.set_debug_mode(0)
        if monitor_task is not None:
            monitor_task.cancel()
        div4_task.cancel()


async def _run_debug_store_aw_before_w(dut: Any, *, pulse_core_reset: bool) -> None:
    """Accept AW with i_debug_mode high and CPU AWUSER zero, then send W."""
    b = Bench(dut)
    div4_task = cocotb.start_soon(_drive_div4(dut))
    monitor_task: Any = None
    fetch_line_addr = 0x1E000
    target_addr = 0x1E040
    target_word_addr = target_addr >> 2
    old_word = 0x00100293
    new_word = 0x01100293

    try:
        await _reset_with_writer(b)
        jtag = JtagDriver(dut, half_period=4 if b.cpu_period else 1)
        dm = DebugModule(Dtm(jtag, idle_cycles=2 if b.cpu_period else 0), cocotb.log)
        await _run_with_soc_clock(b, jtag.reset())
        await _run_with_soc_clock(b, dm.activate())

        # Seed both BRAM lines cleanly with Debug-Mode stores and confirm OLD_WORD in both copies.
        await b.write(fetch_line_addr, 0x00000013, awuser=0, debug_mode=1)
        await b.write(target_addr, old_word, awuser=0, debug_mode=1)
        b.set_debug_mode(0)
        for _ in range(64):
            await b.step()
            if int(dut.slice_all_done.value) and not int(dut.slice_req_valid.value):
                break
        else:
            raise RuntimeError("slice_writer did not drain initial seed writes")

        if await b.read(target_addr, prot=0) != old_word:
            raise RuntimeError("initial data copy seed failed")
        if await b.read(target_addr, prot=4) != old_word:
            raise RuntimeError("initial instruction copy seed failed")

        events: dict[str, Any] = {
            "mirror_pushes": 0,
            "aw_while_busy": False,
            "aw_saw_empty_skid": False,
            "aw_local_w_blocked": False,
            "w_beats": 0,
            "aw_saw_debug_mode": False,
            "aw_saw_user": False,
            "core_reset_high": False,
            "core_reset_cleared": False,
            "saw_debug_soc_rst": False,
            "saw_soc_axi_rst": False,
            "w_debug_mode": None,
        }

        async def monitor() -> None:
            writer = dut.u_slice_writer
            slave = dut.bus_slave

            def snap() -> dict[str, int]:
                return {
                    "debug_soc_rst": int(dut.debug_soc_rst.value),
                    "soc_axi_rst": int(dut.soc_axi_rst.value),
                    "rst_core": int(dut.rst_core.value),
                    "req_valid": int(writer.i_req_valid.value),
                    "req_ready": int(writer.o_req_ready.value),
                    "req_mirror": int(writer.i_req_mirror.value),
                    "req_word": int(writer.i_req_word_addr.value),
                    "awvalid": int(slave.i_axi_awvalid.value),
                    "awready": int(slave.o_axi_awready.value),
                    "local_busy": int(slave.local_busy_q.value),
                    "local_state": int(dut.local_state_q.value),
                    "local_insn": int(dut.local_instruction.value),
                    "wready": int(slave.o_axi_wready.value),
                    "skid_valid": int(slave.w_valid.value),
                    "local_w_ready": int(slave.w_ready.value),
                    "debug_mode": int(dut.i_debug_mode.value),
                    "awuser": int(slave.i_axi_awuser.value),
                    "wvalid": int(slave.i_axi_wvalid.value),
                    "local_user": int(dut.local_req_user.value),
                }

            while True:
                await FallingEdge(dut.i_clk)
                await ReadOnly()
                pre = snap()
                if (
                    pre["req_valid"]
                    and pre["req_ready"]
                    and pre["req_mirror"]
                    and pre["req_word"] == target_word_addr
                ):
                    events["mirror_pushes"] += 1

                if pre["awvalid"] and pre["awready"]:
                    if pre["local_busy"] == 1 and (
                        pre["local_state"] != 0 and pre["local_insn"] == 1
                    ):
                        events["aw_while_busy"] = True
                    # The CPU can send W into an empty skid even when the
                    # local read blocks its output. Hold W off until after AW.
                    events["aw_saw_empty_skid"] = (
                        pre["wready"] == 1
                        and not pre["wvalid"]
                        and not pre["skid_valid"]
                    )
                    events["aw_local_w_blocked"] = pre["local_w_ready"] == 0
                    events["aw_saw_debug_mode"] = pre["debug_mode"] == 1
                    events["aw_saw_user"] = pre["awuser"] == 1

                if pre["wvalid"] and pre["wready"]:
                    events["w_beats"] += 1
                    events["w_debug_mode"] = pre["debug_mode"]
                    events["w_user"] = pre["local_user"] & 1

                await RisingEdge(dut.i_clk)
                await ReadOnly()
                now = snap()
                if now["debug_soc_rst"]:
                    events["saw_debug_soc_rst"] = True
                if now["soc_axi_rst"]:
                    events["saw_soc_axi_rst"] = True
                if now["rst_core"]:
                    events["core_reset_high"] = True
                elif events["core_reset_high"]:
                    events["core_reset_cleared"] = True

        monitor_task = cocotb.start_soon(monitor())
        await b.step()

        # 1. Occupy local port with an instruction-line read (size=5, arprot[2]=1), hold R.
        dut.i_axi_rready.value = 0
        await b.address("ar", fetch_line_addr, size=5, prot=4)
        # Separate AR and AW by at least one SoC period. Otherwise the two
        # crossings can present both addresses on the same idle edge.
        for _ in range(b.soc_steps(1) - 1):
            await b.step()
        if not b.cpu_period:
            for _ in range(20):
                if int(dut.bus_slave.local_busy_q.value) == 1:
                    break
                await b.step()
            else:
                raise RuntimeError(
                    "instruction-line read did not occupy bus_slave.local_busy_q"
                )

        # 2. Let i_debug_mode tag the store to the other BRAM line. Accept AW
        # with CPU AWUSER zero, as in cpu_axi_master, and hold W.
        b.set_debug_mode(1)
        dut.i_axi_wvalid.value = 0
        await b.address("aw", target_addr, size=2, prot=0, user=0)
        for _ in range(20):
            if int(dut.bus_slave.aw_valid_q.value) == 1:
                break
            await b.step()
        else:
            raise RuntimeError("bus_slave did not latch accepted AW")

        # Drain the instruction-line read response while keeping W held off.
        for _ in range(50):
            s = await b.step(axi_rready=1)
            if s["rvalid"]:
                assert s["rresp"] == 0
                assert s["rlast"]
                dut.i_axi_rready.value = 0
                break
        else:
            raise RuntimeError("instruction-line R did not complete")

        if int(dut.bus_slave.aw_valid_q.value) != 1:
            raise RuntimeError("AW slot dropped before core reset phase")

        # 3. Either drop i_debug_mode + pulse core reset as ndmreset does, or hold i_debug_mode=1 (control).
        if pulse_core_reset:
            b.set_debug_mode(0)
            await _run_with_soc_clock(
                b, dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE | DMCONTROL_NDMRESET)
            )
            for _ in range(16):
                await b.step()
            await _run_with_soc_clock(b, dm.dtm.write(DM_DMCONTROL, DMCONTROL_DMACTIVE))
            for _ in range(16):
                await b.step()
                if events["core_reset_cleared"] and not int(dut.o_cpu_rst.value):
                    break
        else:
            for _ in range(16):
                await b.step()

        # 4. Now present W of NEW_WORD and capture B.
        lane = target_addr & (b.bus_bytes - 1)
        for _ in range(50):
            s = await b.step(
                axi_wvalid=1,
                axi_wdata=new_word << (8 * lane),
                axi_wstrb=0xF << lane,
            )
            if s["wready"]:
                dut.i_axi_wvalid.value = 0
                break
        else:
            raise RuntimeError("W handshake timed out")

        bresp: int | None = None
        for _ in range(b.soc_steps(64)):
            s = await b.step(axi_bready=1)
            if s["bvalid"]:
                bresp = s["bresp"]
                dut.i_axi_bready.value = 0
                break
        else:
            raise RuntimeError("B response did not arrive")

        b.set_debug_mode(0)
        for _ in range(64):
            await b.step()
            if int(dut.slice_all_done.value) and not int(dut.slice_req_valid.value):
                break
        else:
            raise RuntimeError("slice_writer failed to settle after W")

        data_val = await b.read(target_addr, prot=0)
        insn_val = await b.read(target_addr, prot=4)

        cocotb.log.info(
            "SOC_AXIL_DEBUG_RESET pulse=%s async=%d pushes=%d bresp=%s "
            "data=%#x insn=%#x events=%s",
            pulse_core_reset,
            bool(b.cpu_period),
            events["mirror_pushes"],
            bresp,
            data_val,
            insn_val,
            events,
        )

        # Check the busy read and both handshakes independently of BRAM data.
        if not events["aw_while_busy"]:
            raise RuntimeError(
                "AW was not accepted while instruction-line read occupied local_busy_q"
            )
        if not events["aw_saw_empty_skid"] or events["w_beats"] != 1:
            raise RuntimeError(f"expected one W beat strictly after AW ({events})")
        if not events["aw_local_w_blocked"]:
            raise RuntimeError(
                "local write path was ready while the read held the port"
            )
        if not events["aw_saw_debug_mode"] or not events["aw_saw_user"]:
            raise RuntimeError(
                f"AW was missing Debug Mode or its internal tag ({events})"
            )
        if pulse_core_reset:
            if not (events["core_reset_high"] and events["core_reset_cleared"]):
                raise RuntimeError(f"core reset did not pulse ({events})")
            if events["saw_debug_soc_rst"] or events["saw_soc_axi_rst"]:
                raise RuntimeError(
                    f"ndmreset unexpectedly asserted debug/axi reset ({events})"
                )
            if events["w_debug_mode"] != 0:
                raise RuntimeError(
                    f"W did not arrive after i_debug_mode dropped ({events})"
                )
        elif events["w_debug_mode"] != 1:
            raise RuntimeError(
                f"no-reset control dropped i_debug_mode before W ({events})"
            )

        assert bresp == 0, f"unexpected AXI BRESP {bresp}"
        assert events["w_user"] == 1, f"lost AW tag at W acceptance: {events}"
        assert events["mirror_pushes"] == 1, f"expected one mirror push: {events}"
        assert data_val == new_word and insn_val == new_word, (
            f"expected patched BRAM copies, data={data_val:#x} insn={insn_val:#x}"
        )
    finally:
        b.set_debug_mode(0)
        if monitor_task is not None:
            monitor_task.cancel()
        div4_task.cancel()


@cocotb.test()
async def debug_store_aw_before_w_no_reset(dut: Any) -> None:
    """With Debug Mode high through AW and W, the store updates both copies."""
    await _run_debug_store_aw_before_w(dut, pulse_core_reset=False)


@cocotb.test(skip=bool(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS")))
async def debug_store_aw_before_w_core_reset_sync(dut: Any) -> None:
    """Check the common-clock Debug-Mode AW tag through core reset."""
    await _run_debug_store_aw_before_w(dut, pulse_core_reset=True)


@cocotb.test(skip=not bool(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS")))
async def debug_store_aw_before_w_core_reset_async(dut: Any) -> None:
    """Asynchronous-clock control: AW-tagged user keeps mirror coherent across core reset."""
    await _run_debug_store_aw_before_w(dut, pulse_core_reset=True)


# The clocks after a core reset in which short_sweeps leaves the bus closed: on
# independent clocks the sweep starts one clock earlier against that reset.
SWEEP_EDGES = (2,) if os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS") else (3,)
READ_STROBES = ("o_fifo0_rd_en", "o_fifo1_rd_en", "o_uart_rx_ready")
WRITE_STROBES = (
    "o_fifo0_wr_en",
    "o_fifo1_wr_en",
    "o_uart_wr_en",
    "o_uart_rx_clear",
    "o_uart_tx_clear",
)
INPUT_READS = (
    (0x4000_0008, "o_fifo0_rd_en"),
    (0x4000_000C, "o_fifo1_rd_en"),
    (0x4000_0004, "o_uart_rx_ready"),
    (0x4000_1000, "o_uart_rx_ready"),
)


class DeviceQueues:
    """Model the UART and MMIO FIFOs, which a core reset does not clear."""

    def __init__(self, dut: Any) -> None:
        """Start with empty input queues."""
        self.dut = dut
        self.input: dict[str, list[int]] = {name: [] for name in READ_STROBES}
        self.events: list[tuple[str, int]] = []
        self.cycle = self.fire = self.reset_rise = self.reset_fall = 0
        self.fire_in_cpu_reset = False

    def load(self, strobe: str, words: list[int]) -> None:
        """Replace one input queue and forget earlier strobes."""
        self.input[strobe][:] = words
        self.events.clear()
        self.drive()

    def drive(self) -> None:
        """Present the head of each input queue."""
        fifo0, fifo1, uart = self.input.values()
        self.dut.i_fifo0_empty.value = int(not fifo0)
        self.dut.i_fifo0_rd_data.value = fifo0[0] if fifo0 else 0
        self.dut.i_fifo1_empty.value = int(not fifo1)
        self.dut.i_fifo1_rd_data.value = fifo1[0] if fifo1 else 0
        self.dut.i_uart_rx_valid.value = int(bool(uart))
        self.dut.i_uart_rx_data.value = uart[0] if uart else 0

    async def run(self) -> None:
        """Pop on each read strobe, and allow no strobe during core reset."""
        dut = self.dut
        in_reset = int(dut.rst_core.value)
        while True:
            await RisingEdge(dut.i_clk)
            self.cycle += 1
            was_reset, in_reset = in_reset, int(dut.rst_core.value)
            if in_reset and not was_reset:
                self.reset_rise = self.cycle
            elif was_reset and not in_reset:
                self.reset_fall = self.cycle
            if int(dut.local_fire.value):
                self.fire = self.cycle
                self.fire_in_cpu_reset = bool(dut.o_cpu_rst.value)
            active = [
                name
                for name in READ_STROBES + WRITE_STROBES
                if int(getattr(dut, name).value)
            ]
            assert not (in_reset and active), f"{active} during core reset"
            for name in active:
                value = (
                    int(getattr(dut, name[:-2] + "data").value)
                    if name.endswith("_wr_en")
                    else 0
                )
                self.events.append((name, value))
                if self.input.get(name):
                    self.input[name].pop(0)
            if active:
                await Timer(1, unit="ps")
                self.drive()


class CpuPort:
    """Hold requests until accepted and drain replies, like a CPU in reset."""

    def __init__(self, b: Bench) -> None:
        """Start with no request on the bus."""
        self.b = b
        self.beats: dict[str, list[dict[str, int]]] = {"ar": [], "aw": [], "w": []}
        self.replies: list[tuple[int, int]] = []

    def read(self, addr: int, size: int = 2, ident: int = 32) -> None:
        """Queue one read address."""
        self.beats["ar"].append(
            {"axi_arid": ident, "axi_araddr": addr, "axi_arsize": size}
        )

    def write(self, addr: int, data: int, size: int = 2, ident: int = 32) -> None:
        """Queue one write address and its data beat."""
        lane = addr & (self.b.bus_bytes - 1)
        self.beats["aw"].append(
            {"axi_awid": ident, "axi_awaddr": addr, "axi_awsize": size}
        )
        self.beats["w"].append(
            {
                "axi_wdata": data << (8 * lane),
                "axi_wstrb": ((1 << (1 << size)) - 1) << lane,
            }
        )

    async def step(self) -> None:
        """Advance one CPU clock and take whatever each channel transfers."""
        inputs = {"axi_rready": 1, "axi_bready": 1}
        for channel, beats in self.beats.items():
            inputs[f"axi_{channel}valid"] = int(bool(beats))
            if beats:
                inputs.update(beats[0])
        sample = await self.b.step(**inputs)
        for channel, beats in self.beats.items():
            if beats and sample[channel + "ready"]:
                beats.pop(0)
        for channel in ("r", "b"):
            if sample[channel + "valid"]:
                self.replies.append((sample[channel + "id"], sample[channel + "resp"]))

    async def finish(self, replies: list[int], *tasks: Any, settle: int = 8) -> None:
        """Collect OKAY for these IDs in any order and pass through a core reset."""
        dut, b = self.b.dut, self.b
        seen = [False, False]
        for _ in range(b.soc_steps(400)):
            await self.step()
            # The CPU issues nothing else until its own reset has come and gone.
            resets = [int(dut.rst_core.value), int(dut.o_cpu_rst.value)]
            seen = [old or bool(level) for old, level in zip(seen, resets)]
            if (
                all(seen)
                and not any(resets)
                and len(self.replies) >= len(replies)
                and all(task.done() for task in tasks)
            ):
                break
        else:
            raise AssertionError("Old requests did not drain after core reset")
        for task in tasks:
            await task
        for _ in range(b.soc_steps(settle)):
            await self.step()
        assert sorted(self.replies) == [(ident, 0) for ident in sorted(replies)]
        self.replies.clear()
        await b.step(axi_rready=0, axi_bready=0)


async def _reach_edges(
    b: Bench,
    edges: tuple[int, ...],
    slope: int,
    attempt: Callable[[int], Awaitable[int]],
) -> int:
    """Move an access across a reset edge until it lands on each listed edge.

    ``attempt`` takes a delay in SoC clocks and returns where the access
    landed. ``slope`` is the direction that a longer delay moves it. With
    independent clocks the landing varies by an edge, so a near miss keeps
    its delay and idle CPU clocks change the phase. Return the last delay.

    An RVY build closes the local bus for its tag sweep on SWEEP_EDGES, where
    nothing lands.
    """
    delay = 4
    for edge in edges:
        if RVY and edge in SWEEP_EDGES:
            continue
        for retry in range(40):
            for _ in range(retry % 7):
                await b.step()
            landed = await attempt(delay)
            if landed == edge:
                break
            if abs(edge - landed) > 1 or retry % 8 == 0:
                delay = max(delay + slope * (edge - landed), 0)
        else:
            raise AssertionError(f"No access landed on edge {edge}")
    return delay


async def _pulse_core_reset(dut: Any, delay: int, width: int) -> None:
    """Reset the core, but not the fabric, for a number of SoC clocks."""
    for _ in range(delay + 1):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    for _ in range(width):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0


@cocotb.test()
async def core_reset_input_reads(dut: Any) -> None:
    """Keep unread input queued when core reset lands on any edge of a read."""
    b = Bench(dut)
    await b.reset()
    queues, port = DeviceQueues(dut), CpuPort(b)
    monitor = cocotb.start_soon(queues.run())
    words = [0x31, 0x32, 0x33]
    taken: set[tuple[int, bool]] = set()

    async def overtake(addr: int, strobe: str, width: int, delay: int) -> int:
        """Reset during a read, then read again as the next program."""
        queues.load(strobe, words)
        port.read(addr)
        reset = cocotb.start_soon(_pulse_core_reset(dut, delay, width))
        await port.finish([32], reset)
        # The pop register loads on the edge that ends the access. It loads
        # only before the edge that raises rst_core, whichever clock enters
        # reset first.
        pops = len(queues.events)
        assert pops == int(queues.fire < queues.reset_rise - 1)
        assert queues.input[strobe] == words[pops:]
        taken.add((pops, queues.fire_in_cpu_reset))
        landed = queues.fire - queues.reset_rise
        assert await b.read(addr) == words[pops]
        assert queues.input[strobe] == words[pops + 1 :]
        return landed

    try:
        for (addr, strobe), width in product(INPUT_READS, (1, 4)):
            taken.clear()
            # Edge 0 is the first cycle with rst_core high.
            await _reach_edges(
                b, (-8, -3, -2, -1, 0), -1, partial(overtake, addr, strobe, width)
            )
            assert {pops for pops, _ in taken} == {0, 1}
            # A fast CPU clock enters reset before rst_core rises. A read that
            # executes in between takes its word, and the CPU drops the reply.
            assert ((1, True) in taken) == (b.cpu_period == 1300)
    finally:
        monitor.cancel()


@cocotb.test()
async def core_reset_held_reads(dut: Any) -> None:
    """Keep unread input when a read waits out a core reset."""
    b = Bench(dut)
    await b.reset()
    queues, port = DeviceQueues(dut), CpuPort(b)
    monitor = cocotb.start_soon(queues.run())
    line_status = 0x4000_1014

    async def serve_ddr(delay: int) -> None:
        """Accept the read ahead in the queue after a delay, then answer it."""
        for _ in range(delay + 1):
            await FallingEdge(dut.i_clk)
        assert int(dut.o_ddr_axi_arvalid.value)
        ident = int(dut.o_ddr_axi_arid.value)
        dut.i_ddr_axi_arready.value = 1
        await FallingEdge(dut.i_clk)
        dut.i_ddr_axi_arready.value = 0
        dut.i_ddr_axi_rid.value = ident
        dut.i_ddr_axi_rlast.value = 1
        dut.i_ddr_axi_rvalid.value = 1
        while True:
            await RisingEdge(dut.i_clk)
            if int(dut.o_ddr_axi_rready.value):
                break
        await FallingEdge(dut.i_clk)
        dut.i_ddr_axi_rvalid.value = 0

    async def abandon(
        addr: int, delay: int, width: int = 4, pause: int = 0, settle: int = 8
    ) -> None:
        """Reset the core around the release of a read blocked behind DDR."""
        dut.i_ddr_axi_arready.value = 0
        port.read(0x8000_0000, size=6, ident=3)
        port.read(addr)
        for _ in range(b.soc_steps(12)):
            await port.step()
        fired = queues.fire
        reset = cocotb.start_soon(_pulse_core_reset(dut, 5, width))
        ddr = cocotb.start_soon(serve_ddr(delay))
        if pause:
            await Timer(pause * b.soc_period, unit="ps")
        await port.finish([3, 32], reset, ddr, settle=settle)
        assert queues.fire > fired

    async def hold_fifo_read(width: int, pause: int, delay: int) -> int:
        """Abandon a FIFO read, then read again as the next program."""
        words = [0x41, 0x42, 0x43]
        queues.load("o_fifo0_rd_en", words)
        # The next read follows the old reply at once and must take its word.
        await abandon(0x4000_0008, delay, width, pause, settle=0)
        pops, fire = len(queues.events), queues.fire
        assert pops == int(fire < queues.reset_rise - 1)
        assert await b.read(0x4000_0008) == words[pops]
        assert queues.input["o_fifo0_rd_en"] == words[pops + 1 :]
        # The monitor has sampled the end of reset by the time this read ends.
        return fire - queues.reset_fall

    try:
        # Edge 0 is the first cycle with rst_core low again. A CPU clock that
        # stops until the reset pulse has passed enters reset at the last
        # moment, which leaves the least time to mark the read.
        for pause, width in product((20, 0) if b.cpu_period else (0,), (1, 4)):
            waits = 12 + await _reach_edges(
                b, (-2, -1, 0, 1, 2, 3), 1, partial(hold_fifo_read, width, pause)
            )
        for addr, strobe in INPUT_READS:
            queues.load(strobe, [0x51, 0x52])
            await abandon(addr, waits)
            assert not queues.events and queues.fire > queues.reset_fall
            assert await b.read(addr) == 0x51
            assert queues.input[strobe] == [0x52]
        # Reading LSR acknowledges a queued BREAK. The old read must not.
        queues.load("o_uart_rx_ready", [0])
        dut.i_uart_rx_break.value = 1
        await abandon(line_status, waits)
        assert not queues.events and queues.fire > queues.reset_fall
        assert await b.read(line_status) & 0x18 == 0x18
        assert await b.read(line_status) & 0x18 == 0
        dut.i_uart_rx_break.value = 0
    finally:
        monitor.cancel()


@cocotb.test()
async def core_reset_output_writes(dut: Any) -> None:
    """Drop late output strobes when core reset lands on any edge of a write."""
    b = Bench(dut)
    await b.reset()
    queues, port = DeviceQueues(dut), CpuPort(b)
    monitor = cocotb.start_soon(queues.run())
    sent: set[bool] = set()

    async def overtake(addr: int, strobes: list[str], latency: int, delay: int) -> int:
        """Reset during a write, then write again as the next program."""
        queues.events.clear()
        port.write(addr, 7)
        # Reset outlasts the access, which must not run after release here.
        reset = cocotb.start_soon(_pulse_core_reset(dut, delay, 16))
        await port.finish([32], reset)
        before = queues.fire + latency < queues.reset_rise
        assert [name for name, _ in queues.events] == strobes * int(before)
        sent.add(before)
        landed = queues.fire - queues.reset_rise
        queues.events.clear()
        await b.write(addr, 7)
        assert [name for name, _ in queues.events] == strobes
        assert all(
            value == 7 for name, value in queues.events if name.endswith("_wr_en")
        )
        return landed

    # The value 7 also enables and clears both UART FIFOs through FCR.
    clears = ["o_uart_rx_clear", "o_uart_tx_clear"]
    try:
        for addr, strobes, latency in (
            (0x4000_0000, ["o_uart_wr_en"], 2),
            (0x4000_1000, ["o_uart_wr_en"], 2),
            (0x4000_0008, ["o_fifo0_wr_en"], 1),
            (0x4000_000C, ["o_fifo1_wr_en"], 1),
            (0x4000_1008, clears, 1),
        ):
            sent.clear()
            await _reach_edges(
                b,
                (-8, -4, -3, -2, -1, 0),
                -1,
                partial(overtake, addr, strobes, latency),
            )
            assert sent == {False, True}
    finally:
        monitor.cancel()


@cocotb.test(
    timeout_time=1,
    timeout_unit="ms",
    skip=not os.environ.get("FROST_SOC_AXIL_HANG_TRIAGE"),
)
async def core_reset_triage_report(dut: Any) -> None:
    """Send no byte of a hang report after the edge that raises core reset."""
    b = Bench(dut)
    await b.reset()
    queues = DeviceQueues(dut)
    monitor = cocotb.start_soon(queues.run())
    report = b"\n!!HANG c=00000000"
    dut.i_uart_tx_ready.value = 1

    async def interrupt(delay: int) -> int:
        """Reset this many clocks into a report and return its first clock."""
        await RisingEdge(dut.gen_hang_triage.u_hang_triage.o_active)
        start = queues.cycle
        reset = cocotb.start_soon(_pulse_core_reset(dut, delay, 4))
        await RisingEdge(dut.rst_core)
        await FallingEdge(dut.rst_core)
        await reset
        return start

    try:
        # The console is quiet, so a report starts after each reset. It loads
        # a byte on every second edge. Reset on each edge of its first bytes.
        for delay in range(24):
            queues.events.clear()
            start = await _run_with_soc_clock(b, interrupt(delay))
            sent = bytes(value for _, value in queues.events)
            assert {name for name, _ in queues.events} <= {"o_uart_wr_en"}
            # A byte loaded before the edge that raises rst_core completes.
            assert sent == report[: (queues.reset_rise - start - 1) // 2], delay
    finally:
        monitor.cancel()


@cocotb.test()
async def sysreset_keeps_input(dut: Any) -> None:
    """Send the byte before SYSRESET and keep input for the next program."""
    b = Bench(dut)
    await b.reset()
    queues, port = DeviceQueues(dut), CpuPort(b)
    monitor = cocotb.start_soon(queues.run())
    try:
        for strobe, words in zip(READ_STROBES, ([1, 2], [3, 4], [5, 6, 7])):
            queues.load(strobe, words)
        await b.write(0x4000_0000, 0x5A)
        rise = queues.reset_rise
        port.write(0x4002_F000, 0x7777, size=1)
        for _ in range(b.soc_steps(100)):
            await port.step()
            if queues.reset_rise != rise:
                break
        else:
            raise AssertionError("SYSRESET did not reset the core")
        await port.finish([32])
        assert queues.events == [("o_uart_wr_en", 0x5A)]
        for addr, strobe in INPUT_READS:
            word = queues.input[strobe][0]
            queues.events.clear()
            assert await b.read(addr) == word
            assert [name for name, _ in queues.events] == [strobe]
        assert queues.input == dict(zip(READ_STROBES, ([2], [4], [7])))
    finally:
        monitor.cancel()


@cocotb.test()
async def cold_start_strobes(dut: Any) -> None:
    """Clear every strobe on the first clock edge in reset, however it powered up."""
    resets = {"i_rst", "i_ddr_axi_rst", "i_power_on_rst"}
    for signal in dut:
        if signal._name.startswith("i_"):
            signal.value = Immediate(int(signal._name in resets))
    await Timer(1, unit="ns")
    for addr in (0x4000_0000, 0x4000_1000, 0x4000_0008, 0x4000_000C, 0x4000_1008):
        assert int(dut.rst_core.value), "power-on reset presets rst_core"
        # The worst state: every strobe set and a store waiting in the pipeline.
        for name, value in (
            ("data_memory_address_registered", addr),
            ("data_memory_byte_write_enable_registered", 0xFF),
            ("ns_lcr", 0),
            ("cpu_uart_wr_en", 1),
            ("mmio_fifo0_read_pulse", 1),
            ("mmio_fifo1_read_pulse", 1),
            ("mmio_uart_rx_ready_pulse", 1),
            ("ns16550_rbr_read_pulse", 1),
        ):
            getattr(dut, name).value = Immediate(value)
        await Timer(1, unit="ns")
        assert int(dut.o_uart_wr_en.value) and int(dut.o_fifo0_rd_en.value)
        for _ in range(4):
            dut.i_clk.value = dut.i_cpu_clk.value = 1
            await Timer(1, unit="ns")
            active = [
                name
                for name in READ_STROBES + WRITE_STROBES
                if int(getattr(dut, name).value)
            ]
            assert not active, f"{active} after a reset edge at {addr:#x}"
            dut.i_clk.value = dut.i_cpu_clk.value = 0
            await Timer(1, unit="ns")


@cocotb.test()
async def short_reset_slice_writer(dut: Any) -> None:
    """Mirror a store queued across a one-clock external reset before its OKAY."""
    b = Bench(dut)
    tasks = [cocotb.start_soon(_drive_div4(dut))]
    port, writer = CpuPort(b), dut.u_slice_writer
    addr = 0x1E040
    data = cycle = accepted = reset_end = 0
    mirrored: list[int] = []

    async def watch_store() -> None:
        """Note the clocks that accept the store and end the writer's reset."""
        nonlocal cycle, accepted, reset_end
        while True:
            await RisingEdge(dut.i_clk)
            cycle += 1
            if int(dut.debug_soc_rst.value):
                reset_end = cycle + 1
            if int(dut.local_valid.value) and int(dut.local_ready.value):
                if int(dut.local_req_write.value):
                    accepted = cycle

    async def watch_mirror() -> None:
        """Record each word written to the instruction copy."""
        while True:
            await FallingEdge(dut.i_clk_div4)
            if int(writer.o_imem_we.value):
                assert int(writer.o_port_a_byte_addr.value) == addr
                mirrored.append(int(writer.o_port_a_data.value))

    async def pulse(phase: int, delay: int) -> None:
        """Reset for one clock, and let the DDR write go after a delay."""
        await RisingEdge(dut.i_clk_div4)
        for _ in range(phase + 1):
            await FallingEdge(dut.i_clk)
        for clock in range(max(delay, 4) + 5):
            dut.i_rst.value = int(clock == 4)
            dut.i_ddr_axi_awready.value = int(clock == delay)
            dut.i_ddr_axi_wready.value = int(clock == delay)
            await FallingEdge(dut.i_clk)
        dut.i_ddr_axi_bid.value = 3
        dut.i_ddr_axi_bvalid.value = 1
        while True:
            await RisingEdge(dut.i_clk)
            if int(dut.o_ddr_axi_bready.value):
                break
        await FallingEdge(dut.i_clk)
        dut.i_ddr_axi_bvalid.value = 0

    def counts() -> tuple[int, int]:
        return int(writer.req_count_q.value), int(writer.done_count_q.value)

    async def store(phase: int, delay: int) -> int:
        """Queue a store behind a DDR write and release it around the reset."""
        nonlocal data
        data += 1
        # One store since the last reset, so a count that outlives this reset
        # equals the count of the queued store.
        assert counts() == (1, 1)
        port.write(0x8000_0000, 0, size=6, ident=3)
        port.write(addr, data)
        for _ in range(b.soc_steps(12)):
            await port.step()
        mirrored.clear()
        reset = cocotb.start_soon(pulse(phase, delay))
        for _ in range(b.soc_steps(200)):
            await port.step()
            if (32, 0) in port.replies:
                assert mirrored == [data], (
                    f"OKAY with {mirrored} in the instruction copy: phase {phase}, "
                    f"store {accepted - reset_end} clocks after the reset"
                )
            if (
                reset.done()
                and len(port.replies) == 2
                and not int(dut.rst_core.value)
                and not int(dut.o_cpu_rst.value)
            ):
                break
        else:
            raise AssertionError("The queued store did not finish")
        await reset
        # The reset cancels a store that the local port already holds.
        landed = accepted - reset_end
        cancelled = landed < 0
        assert sorted(port.replies) == [(3, 0), (32, 2 if cancelled else 0)]
        assert mirrored == ([] if cancelled else [data])
        port.replies.clear()
        await b.step(axi_rready=0, axi_bready=0)
        if cancelled:
            await b.write(addr, data, debug_mode=1)
        assert await b.read(addr) == data
        assert await b.read(addr, prot=4) == data
        return landed

    try:
        await _reset_with_writer(b)
        tasks += [cocotb.start_soon(watch()) for watch in (watch_store, watch_mirror)]
        await b.write(addr, data, debug_mode=1)
        # Edge 0 is the first clock after the writer's core side leaves reset.
        # On a common clock the writer can take ten more clocks to restart.
        edges = tuple(range(-4, 4 if b.cpu_period else 12))
        for phase in range(4):
            await _reach_edges(b, edges, 1, partial(store, phase))
    finally:
        b.set_debug_mode(0)
        for task in tasks:
            task.cancel()


@cocotb.test(skip=bool(os.environ.get("FROST_SOC_AXIL_CPU_PERIOD_PS")))
async def timer_alias_atomic_rollover(dut: Any) -> None:
    """Place a carry inside held R and B responses on the common clock."""
    b = Bench(dut)
    # Reset the divided-clock completion count left by earlier debug stores.
    div4_task = cocotb.start_soon(_drive_div4(dut))
    try:
        await _reset_with_writer(b)
    finally:
        div4_task.cancel()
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
