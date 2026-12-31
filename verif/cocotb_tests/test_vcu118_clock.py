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


"""Measure the three VCU118 board clocks across reference loss and SW5."""

import os
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge, Timer
import pytest

from config import RVY

REF_HZ = 300_000_000
HALF_PS = 1667
WINDOW = 480  # Integral counts even for CPU/4 at every supported frequency.


def check_ratios(hz: int, cpu: int, divided: int, freerun: int) -> None:
    """Compare consumer edge counts to the requested rate, independent of MMCM settings."""
    # The rounded reference and half-VCO periods can move one edge across
    # a window boundary. The reference divider itself must be exact.
    assert abs(cpu - WINDOW * hz / REF_HZ) <= 1, ("CPU", cpu, hz)
    assert abs(divided - WINDOW * hz / (4 * REF_HZ)) <= 1, ("CPU/4", divided, hz)
    assert freerun == WINDOW // 2, ("free-running", freerun)


class Reference:
    """Drive SYSCLK1 and check downstream resets even with the clock paused."""

    def __init__(self, dut: Any) -> None:
        """Connect to the board's actual clock and reset consumers."""
        self.dut = dut
        self.ddr = dut.gen_real_ddr.ddr_subsystem
        self.init = dut.gen_real_ddr.u_ddr_init
        self.phase: bool | None = None
        self.free_edges = 0
        self.held: tuple[int, int, int] | None = None
        # Keep the stubbed DDR controller quiet during clock measurement tests.
        self.ddr.mem_ok.value = 0
        self.ddr.S00_AXI_awready.value = 0
        self.ddr.S00_AXI_wready.value = 0
        self.ddr.S00_AXI_bvalid.value = 0
        self.ddr.S00_AXI_bresp.value = 0

    async def monitor_freerun(self) -> None:
        """Count edges until the bounded driver ends, including during pauses."""
        while True:
            await RisingEdge(self.dut.freerun_clk_150)
            self.free_edges += 1

    def counts(self) -> tuple[int, int, int]:
        """Include all consumer edges, including edges between SYSCLK1 samples."""
        return (
            int(self.ddr.cpu_edges.value),
            int(self.ddr.jtag_edges.value),
            self.free_edges,
        )

    def check(self, locked: bool) -> None:
        """Require lock to qualify both controller and transport release."""
        assert bool(self.dut.cpu_clock_locked.value) == locked
        assert bool(self.ddr.sys_reset.value) != locked
        ready = bool(self.ddr.cpu_aresetn.value)
        assert bool(self.dut.u_frost_subsystem.i_ddr_axi_rst_n.value) == ready
        if not RVY or not locked:
            assert ready == locked
            self.held = None
        else:
            # Sixteen CPU/4 edges, then three CPU edges. The first sample can
            # miss one CPU/4 edge after lock.
            if self.held is None:
                self.held = self.counts()
            edges = self.counts()[1] - self.held[1]
            if edges < 15:
                assert not ready, edges
            elif edges >= 17:
                assert ready, edges
        if not locked:
            assert not self.init.i_rst_n.value
        assert bool(self.dut.freerun_clk_150.value) == self.phase

    async def cycle(self, locked: bool) -> None:
        """Check both halves of the reference period and the independent divider."""
        self.dut.sysclk1_300_p.value = 1
        self.dut.sysclk1_300_n.value = 0
        await Timer(HALF_PS, unit="ps")
        observed = bool(self.dut.freerun_clk_150.value)
        if self.phase is None:
            self.phase = observed
        else:
            self.phase = not self.phase
        self.check(locked)
        self.dut.sysclk1_300_p.value = 0
        self.dut.sysclk1_300_n.value = 1
        await Timer(HALF_PS, unit="ps")
        self.check(locked)

    async def acquire(self) -> None:
        """Exercise live output clocks before the fourth good reference edge."""
        before = self.counts()
        for _ in range(3):
            await self.cycle(False)
        assert self.counts()[0] > before[0] and self.counts()[1] > before[1]
        await self.cycle(True)
        for _ in range(240 if RVY else 12):
            await self.cycle(True)
        assert self.init.i_rst_n.value

    async def measure(self, hz: int) -> None:
        """Measure a full window and reject a swapped pair of clock traces."""
        start = self.counts()
        for _ in range(WINDOW):
            await self.cycle(True)
        cpu, divided, free = (end - old for end, old in zip(self.counts(), start))
        self.dut._log.info(
            "%d reference periods: CPU=%d CPU/4=%d free=%d", WINDOW, cpu, divided, free
        )
        check_ratios(hz, cpu, divided, free)
        with pytest.raises(AssertionError, match="CPU"):
            check_ratios(hz, divided, cpu, free)

    async def stopped(self) -> None:
        """Verify a whole quiet interval, including asynchronous reset assertion."""
        self.check(False)
        before = self.counts()
        await Timer(40, unit="ns")
        self.check(False)
        assert self.counts() == before
        assert not self.ddr.cpu_clk.value and not self.ddr.jtag_clk.value


@cocotb.test(timeout_time=20, timeout_unit="us")
async def reference_loss_and_reset(dut: Any) -> None:
    """Acquire, lose the reference, reacquire, then reset with SYSCLK1 live."""
    hz = int(os.environ["VCU118_EXPECTED_HZ"])
    ref = Reference(dut)
    dut.sysclk1_300_p.value = 0
    dut.sysclk1_300_n.value = 1
    dut.cpu_reset.value = 1
    monitor = cocotb.start_soon(ref.monitor_freerun())
    await Timer(1, unit="ns")
    base = ref.counts()
    for _ in range(8):
        await ref.cycle(False)
    cpu, divided, free = ref.counts()
    assert (cpu, divided) == base[:2]
    assert free - base[2] == 4
    dut.cpu_reset.value = 0
    await ref.acquire()
    await ref.measure(hz)

    # Leave SW5 released. A missing input must drop lock on its own.
    await Timer(8, unit="ns")
    await ref.stopped()
    await ref.acquire()
    await ref.measure(hz)

    # SW5 must also drop lock without waiting for a new reference edge.
    dut.cpu_reset.value = 1
    await Timer(1, unit="ns")
    ref.check(False)
    before = ref.counts()
    for _ in range(8):
        await ref.cycle(False)
    assert ref.counts() == (before[0], before[1], before[2] + 4)
    dut.cpu_reset.value = 0
    await ref.acquire()
    await ref.measure(hz)

    # A button pulse entirely inside a reference gap cannot itself relock.
    await Timer(8, unit="ns")
    dut.cpu_reset.value = 1
    await ref.stopped()
    dut.cpu_reset.value = 0
    await Timer(8, unit="ns")
    ref.check(False)
    await ref.acquire()
    await ref.measure(hz)
    monitor.cancel()
