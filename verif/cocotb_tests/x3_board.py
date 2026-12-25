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

"""Digital clocks and DDR peers at the X3 board's generated-IP boundaries."""

from collections import deque
from dataclasses import dataclass, replace
import os
from typing import Any

from cocotb.clock import Clock
from cocotb.triggers import Timer

DIV = int(os.environ["X3_RESET_DIV"])
GTY = DIV <= 2
PERIOD_PS = 3104 * DIV
WORDS = [0, 64, 128, 192]
ON_OFF, STATUS, COUNT = 0x40000008, 0x40000000, 0x4000000C
POLL = 16
HOLD_CYCLES = 20
CHANNELS = ("AW", "W", "AR", "JAW", "JW")


@dataclass(frozen=True)
class Sample:
    """Values before a rising edge (or during a clock stop)."""

    fabric: bool
    loader: bool
    core: bool
    busy: bool
    calibrated: bool
    valid: tuple[str, ...]
    taken: tuple[str, ...] = ()


class X3Board:
    """Drive the GTY or MMCM and sample all three SmartConnect master ports."""

    def __init__(self, dut: Any) -> None:
        """Connect to the selected clock source and real board instances."""
        self.dut = dut
        self.d = dut.ddr_subsystem
        self.j = self.d.s01
        self.cpu = dut.subsystem
        self.init = dut.ddr_initializer
        self.ecc = dut.ecc_reader
        if GTY:
            self.source = dut.gen_gty_cpu_clock.cpu_clock_source
            self.clk = self.source.o_clk
            self.lock = self.source.o_locked
        else:
            gen = dut.gen_mmcm_cpu_clock
            self.source = gen.mixed_mode_clock_manager
            self.clk = self.source.oscillator
            self.lock = self.source.lock
        self.phase = 0
        self.lock_delay = 0
        self.stall: set[str] = set()
        self.addresses: list[int] = []
        self.beats = 0
        self.responses: list[int] = []
        self.reads: list[int] = []
        self.polls = 0
        self.aw: deque[int] = deque()
        self.w = 0
        self.b: deque[int] = deque()
        self.r: int | None = None
        self.jaw = self.jw = False
        self.accepted: list[str] = []
        self.init_low = self.reader_low = 0
        # Let the BRAM loader hold the stubbed CPU in reset.
        self.follow_loader = False

    def sample(self) -> Sample:
        """Observe reset and VALID independently of READY or the model queues."""
        d = self.d
        pins = (
            d.S00_AXI_awvalid,
            d.S00_AXI_wvalid,
            d.ECC_AXI_arvalid,
            self.j.awvalid,
            self.j.wvalid,
        )
        return Sample(
            bool(d.cpu_aresetn.value),
            bool(d.jtag_aresetn.value),
            bool(self.cpu.i_rst_n.value),
            bool(self.init.o_busy.value),
            bool(self.dut.mem_ok_synced.value),
            tuple(name for name, pin in zip(CHANNELS, pins) if pin.value),
        )

    def edges(self) -> tuple[int, int, int]:
        """Count actual clock edges, including the independently running UI."""
        return (
            int(self.d.cpu_edges.value),
            int(self.d.jtag_edges.value),
            int(self.d.ui_edges.value),
        )

    def reset_counts(self) -> tuple[int, ...]:
        """Count fabric reset on each clock, then initializer, reader and loader reset."""
        return (
            int(self.d.cpu_low.value),
            int(self.d.jtag_low.value),
            int(self.d.ui_low.value),
            self.init_low,
            self.reader_low,
            int(self.d.loader_low.value),
            int(self.d.overlap.value),
        )

    def _flush(self) -> None:
        self.aw.clear()
        self.w = 0
        self.b.clear()
        self.r = None
        self.jaw = self.jw = False

    async def calibration(self, ready: bool, *, lose_pending: bool = False) -> None:
        """Change calibration, optionally losing work without signaling reset."""
        if lose_pending:
            assert not ready
            self._flush()
        self.d.mem_ok.value = int(ready)
        await Timer(1, unit="ps")
        assert bool(self.dut.mem_ok.value) == ready
        self._drive()
        await Timer(1, unit="ps")
        if not ready:
            assert not self.d.S00_AXI_bvalid.value and not self.d.ECC_AXI_rvalid.value

    async def supervisor(self, good: bool) -> None:
        """GTY falls asynchronously and rises after two main edges. MMCM uses raw LOCKED."""
        self.lock_delay = 2 if good and GTY else 0
        self.lock.value = int(good and not GTY)
        await Timer(1, unit="ps")
        assert bool(self.dut.cpu_clock_locked.value) == (good and not GTY)
        if not good:
            assert self.d.sys_reset.value and not self.d.cpu_aresetn.value
            self._new_epoch()
        self._drive()

    def _new_epoch(self) -> None:
        self._flush()
        self.addresses.clear()
        self.beats = 0
        self.responses.clear()
        self.reads.clear()
        self.polls = 0
        self.accepted.clear()

    async def pulse_ui_reset(self, *, running: bool = False) -> None:
        """Lose controller work with lock high and the CPU clocks running or stopped."""
        before = self.edges()
        self.d.ui_reset.value = 1
        self._new_epoch()
        await Timer(1, unit="ps")
        self._drive()
        quiet = Sample(False, False, False, True, False, ())
        assert self.sample() == quiet
        if running:
            for _ in range(8):
                assert await self.tick() == quiet
            assert self.edges()[:2] == (before[0] + 8, before[1] + 2)
        else:
            await Timer(9, unit="ns")
            assert self.edges()[:2] == before[:2]
        assert self.dut.cpu_clock_locked.value and not self.d.sys_reset.value
        assert self.edges()[2] >= before[2] + 2
        assert self.sample() == quiet
        assert not self.ecc.addr_done_q.value and not self.init.started_q.value
        self.d.ui_reset.value = 0
        await Timer(1, unit="ps")
        assert not self.d.cpu_aresetn.value and not self.d.sys_reset.value

    def _drive(self) -> None:
        d, j = self.d, self.j
        live = bool(d.cpu_aresetn.value and d.mem_ok.value)
        for key, pin in zip(
            CHANNELS,
            (
                d.S00_AXI_awready,
                d.S00_AXI_wready,
                d.ECC_AXI_arready,
                j.awready,
                j.wready,
            ),
        ):
            pin.value = int(live and key not in self.stall)
        d.S00_AXI_arready.value = int(live)
        d.S00_AXI_bvalid.value = int(live and bool(self.b) and "B" not in self.stall)
        d.ECC_AXI_rvalid.value = int(
            live and self.r is not None and "R" not in self.stall
        )
        d.ECC_AXI_rdata.value = int(self.r == ON_OFF)
        j.bvalid.value = int(live and self.jaw and self.jw)

    def _handshakes(self, divided: bool) -> None:
        d, j = self.d, self.j
        assert not d.S00_AXI_arvalid.value  # idle CPU stub
        assert not d.ECC_AXI_awvalid.value and not d.ECC_AXI_wvalid.value
        if d.S00_AXI_bvalid.value and d.S00_AXI_bready.value:
            assert not d.S00_AXI_bresp.value
            self.responses.append(self.b.popleft())
            self.accepted.append("B")
        if d.S00_AXI_awvalid.value and d.S00_AXI_awready.value:
            assert self.init.o_busy.value and not d.S00_AXI_awid.value
            assert int(d.S00_AXI_awsize.value) == 6 and not d.S00_AXI_awlen.value
            addr = int(d.S00_AXI_awaddr.value)
            self.addresses.append(addr)
            self.aw.append(addr)
            self.accepted.append("AW")
        if d.S00_AXI_wvalid.value and d.S00_AXI_wready.value:
            assert d.S00_AXI_wlast.value and not d.S00_AXI_wdata.value
            assert int(d.S00_AXI_wstrb.value) == (1 << 64) - 1
            self.w += 1
            self.beats += 1
            self.accepted.append("W")
        if self.aw and self.w:
            self.b.append(self.aw.popleft())
            self.w -= 1
        if d.ECC_AXI_rvalid.value and d.ECC_AXI_rready.value:
            assert self.r is not None
            self.r = None
            self.accepted.append("R")
        if d.ECC_AXI_arvalid.value and d.ECC_AXI_arready.value:
            assert self.r is None
            self.r = int(d.ECC_AXI_araddr.value)
            assert self.r in (ON_OFF, STATUS, COUNT)
            self.reads.append(self.r)
            self.accepted.append("AR")
        if divided:
            if j.bready.value and j.bvalid.value:
                self.jaw = self.jw = False
                self.accepted.append("JB")
            if j.awvalid.value and j.awready.value:
                assert not self.jaw and int(j.awaddr.value) == 64
                self.jaw = True
                self.accepted.append("JAW")
            if j.wvalid.value and j.wready.value:
                assert (
                    not self.jw
                    and int(j.wdata.value) == 0x12345678
                    and int(j.wstrb.value) == 15
                )
                self.jw = True
                self.accepted.append("JW")

    async def tick(self) -> Sample:
        """Sample settled handshakes before driving the two related clocks."""
        self._drive()
        await Timer(PERIOD_PS // 2, unit="ps")
        before = self.sample()
        assert before.fabric == bool(self.cpu.i_ddr_axi_rst_n.value)
        divided = self.phase == 0
        edges = self.edges()
        self.init_low += int(not self.init.i_rst_n.value)
        self.reader_low += int(self.ecc.i_rst.value)
        count = len(self.accepted)
        self.polls += int(self.cpu.i_ecc_poll.value)
        self._handshakes(divided)
        if not before.fabric:
            assert len(self.accepted) == count, "accepted a transfer in fabric reset"
        self.clk.value = 1
        if GTY:
            self.source.o_clk_div4.value = int(self.phase < 2)
        await Timer(1, unit="ps")
        assert self.d.cpu_clk.value and bool(self.d.jtag_clk.value) == (self.phase < 2)
        assert self.edges()[:2] == (edges[0] + 1, edges[1] + divided)
        if self.lock_delay:
            self.lock_delay -= 1
            assert not self.dut.cpu_clock_locked.value
            if not self.lock_delay:
                self.lock.value = 1
        await Timer(PERIOD_PS // 2 - 1, unit="ps")
        self.clk.value = 0
        # Stub the registered consumer reset. Keep the reader's fabric
        # reset independent even if calibration alone holds the CPU.
        loader = self.cpu.programming
        held = self.follow_loader and not (
            loader.o_programming_rst_n.value and loader.o_image_load_rst_n.value
        )
        self.cpu.o_ecc_consumer_rst.value = int(held or not before.core)
        self.phase = (self.phase + 1) % 4
        await Timer(1, unit="ps")
        assert not self.d.cpu_clk.value
        return replace(before, taken=tuple(self.accepted[count:]))

    async def advance(self, count: int) -> None:
        """Run an exact number of CPU clocks."""
        for _ in range(count):
            await self.tick()

    async def align(self, phase: int) -> None:
        """Choose the phase of the next edge relative to CPU/4."""
        await self.advance((phase - self.phase) % 4)
        assert self.phase == phase

    async def prepare(self) -> None:
        """Reach locked clocks with calibration low and all requesters held."""
        assert int(self.dut.CPU_CLK_DIV.value) == DIV
        assert (
            int(self.init.REGION_BYTES.value) == 256
            and int(self.ecc.POLL_CYCLES.value) == POLL
        )
        self.cpu.o_ecc_consumer_rst.value = 1
        self.clk.value = 0
        if GTY:
            self.source.o_clk_div4.value = 0
        self.j.start.value = 0
        self.d.ui_reset.value = 1
        self.cpu.o_ddr_axi_arvalid.value = 0
        self.cpu.o_ddr_axi_awvalid.value = self.cpu.o_ddr_axi_wvalid.value = 0
        self.cpu.o_ddr_axi_rready.value = self.cpu.o_ddr_axi_bready.value = 1
        self.d.S00_AXI_rvalid.value = self.d.ECC_AXI_bvalid.value = 0
        self.d.ECC_AXI_awready.value = self.d.ECC_AXI_wready.value = 0
        self.d.S00_AXI_bid.value = self.d.S00_AXI_bresp.value = (
            self.d.ECC_AXI_rresp.value
        ) = 0
        Clock(self.d.ui_clk, 3000, unit="ps").start()
        Clock(self.dut.i_sysclk_p, 3334, unit="ps").start()
        await self.calibration(False)
        await self.supervisor(False)
        if not GTY:
            # Flush once after t=0 settles so BUFGCE_DIV.O matches phase.
            self.clk.value = 1
            await Timer(1, unit="ps")
            self.clk.value = 0
            await Timer(1, unit="ps")
            self.phase = int(
                self.dut.gen_mmcm_cpu_clock.divided_clock_buffer.gen_divide.phase.value
            )
        await self.advance(12)
        await self.supervisor(True)
        # The controller must leave system reset while its UI still holds
        # the fabric in reset. Only count overlap after the UI is ready.
        start_edge = self.edges()[1]
        while self.d.sys_reset.value:
            assert not self.d.cpu_aresetn.value
            await self.tick()
        assert self.edges()[1] - start_edge >= 16
        await self.advance(12)
        assert not self.d.sys_reset.value and not self.d.cpu_aresetn.value
        self.d.ui_reset.value = 0
        start = self.reset_counts()
        while not self.d.cpu_aresetn.value:
            assert self.sample() == Sample(False, False, False, True, False, ())
            await self.tick()
        low = tuple(end - old for end, old in zip(self.reset_counts(), start))
        assert min(low) >= 16 and low[0] == low[3] == low[4], low
        assert self.sample() == Sample(True, False, False, True, False, ())
        assert not self.accepted and not self.init.started_q.value

    async def boot(self) -> None:
        """Scrub from zero, withhold the final B, then observe both releases."""
        await self.prepare()
        await self.calibration(True)
        for _ in range(32):
            before = await self.tick()
            assert not before.core and not before.loader
            if len(self.responses) == 3:
                break
        assert self.addresses == WORDS and self.beats == 4 and list(self.b) == [192]
        self.stall.add("B")
        await self.advance(8)
        assert self.responses == WORDS[:3] and self.init.o_busy.value
        assert (
            not self.cpu.i_rst_n.value
            and not self.d.jtag_aresetn.value
            and not self.reads
        )
        self.stall.clear()
        await self.tick()
        assert self.responses == WORDS and not self.init.o_done.value
        await self.tick()
        assert self.init.o_done.value
        for _ in range(HOLD_CYCLES):
            assert not self.cpu.i_rst_n.value
            await self.tick()
        assert (
            self.init.o_done.value
            and self.cpu.i_rst_n.value
            and self.d.jtag_aresetn.value
        )
        # The port-only subsystem models programming reset through this edge.
        assert self.reads == [ON_OFF] and self.polls == 0
        await self.advance(8)
        assert self.reads == [ON_OFF, STATUS, COUNT] and self.polls == 1

    async def loader_write(self, stall: str) -> None:
        """Start a loader write and hold exactly one of its two channels."""
        assert self.d.jtag_aresetn.value and not self.j.busy.value
        self.stall.add(stall)
        self.j.start.value = 1
        await self.advance(8)
        self.j.start.value = 0
        assert self.j.busy.value and stall in self.sample().valid
        assert (self.jaw, self.jw) == (stall == "JW", stall == "JAW")
