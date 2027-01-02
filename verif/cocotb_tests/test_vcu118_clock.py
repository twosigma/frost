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
from cocotb.triggers import Event, FallingEdge, First, RisingEdge, Timer
import pytest

from config import RVY

REF_HZ = 300_000_000
HALF_PS = 1667
WINDOW = 480  # Integral counts even for CPU/4 at every supported frequency.
DIV4_HOLD_EDGES = 16  # ddr_hold_q[15:0] on divided_clock_by_4.
CPU_SYNC_EDGES = 3  # fabric_sync_q[1:0] + fabric_ready_q on main_clock.


def check_ratios(hz: int, cpu: int, divided: int, freerun: int) -> None:
    """Compare consumer edge counts to the requested rate, independent of MMCM settings."""
    # The rounded reference and half-VCO periods can move one edge across
    # a window boundary. The reference divider itself must be exact.
    assert abs(cpu - WINDOW * hz / REF_HZ) <= 1, ("CPU", cpu, hz)
    assert abs(divided - WINDOW * hz / (4 * REF_HZ)) <= 1, ("CPU/4", divided, hz)
    assert freerun == WINDOW // 2, ("free-running", freerun)


class ReleaseMonitor:
    """Check the exact RVY transport reset release: 16 CPU/4 edges then 3 CPU edges."""

    def __init__(self, dut: Any, stop_event: Event) -> None:
        """Attach to the board's clock, reset request, and DDR edge counters."""
        self.dut = dut
        self.ddr = dut.gen_real_ddr.ddr_subsystem
        self.stop_event = stop_event
        self.cpu_at_div4: dict[int, int] = {}
        self.releases = 0
        self.observed: list[tuple[int, int]] = []
        self.error: AssertionError | None = None

    def _fail(self, msg: str) -> None:
        if self.error is None:
            self.error = AssertionError(msg)

    def check_ok(self) -> None:
        """Raise the first recorded exact-edge failure immediately."""
        if self.error is not None:
            raise self.error

    async def track_div4(self) -> None:
        """Map each CPU/4 edge index to the CPU edge count at that edge."""
        while not self.stop_event.is_set():
            await First(
                RisingEdge(self.dut.divided_clock_by_4),
                self.stop_event.wait(),
            )
            if self.stop_event.is_set():
                return
            div4_e = int(self.ddr.jtag_edges.value)
            cpu_e = int(self.ddr.cpu_edges.value)
            self.cpu_at_div4[div4_e] = cpu_e
            if len(self.cpu_at_div4) > 64:
                self.cpu_at_div4.pop(min(self.cpu_at_div4))

    async def watch(self) -> None:
        """Measure every 0 -> 1 release of cpu_aresetn after fabric_reset_request falls."""
        while not self.stop_event.is_set():
            while int(self.dut.fabric_reset_request.value):
                await First(
                    FallingEdge(self.dut.fabric_reset_request),
                    self.stop_event.wait(),
                )
                if self.stop_event.is_set():
                    return
            if int(self.ddr.cpu_aresetn.value):
                self._fail(
                    "cpu_aresetn was already high when fabric_reset_request fell"
                )
            start_div4 = int(self.ddr.jtag_edges.value)
            ready = RisingEdge(self.ddr.cpu_aresetn)
            reassert = RisingEdge(self.dut.fabric_reset_request)
            winner = await First(ready, reassert, self.stop_event.wait())
            if self.stop_event.is_set():
                return
            if winner is reassert:
                continue
            div4_now = int(self.ddr.jtag_edges.value)
            cpu_now = int(self.ddr.cpu_edges.value)
            div4_delta = div4_now - start_div4
            cpu_base = self.cpu_at_div4.get(div4_now)
            cpu_delta = -1 if cpu_base is None else cpu_now - cpu_base
            self.observed.append((div4_delta, cpu_delta))
            self.releases += 1
            if bool(self.dut.u_frost_subsystem.i_ddr_axi_rst_n.value) != bool(
                self.ddr.cpu_aresetn.value
            ):
                self._fail("i_ddr_axi_rst_n diverged from cpu_aresetn at release")
            if div4_delta != DIV4_HOLD_EDGES:
                self._fail(
                    f"expected {DIV4_HOLD_EDGES} CPU/4 edges before release, got {div4_delta}"
                )
            elif cpu_delta != CPU_SYNC_EDGES:
                self._fail(
                    f"expected {CPU_SYNC_EDGES} CPU edges after CPU/4 edge {DIV4_HOLD_EDGES}, got {cpu_delta}"
                )
            while not int(self.dut.fabric_reset_request.value):
                fall = FallingEdge(self.ddr.cpu_aresetn)
                reassert = RisingEdge(self.dut.fabric_reset_request)
                winner = await First(fall, reassert, self.stop_event.wait())
                if self.stop_event.is_set():
                    return
                if winner is fall and not int(self.dut.fabric_reset_request.value):
                    self._fail("cpu_aresetn dropped while fabric_reset_request was low")
                    break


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
        self.check_polled_release = True
        self.polled_first_ready: list[int] = []
        self._saw_ready_this_hold = False
        # Keep the stubbed DDR controller quiet during clock measurement tests.
        self.ddr.mem_ok.value = 0
        self.ddr.S00_AXI_awready.value = 0
        self.ddr.S00_AXI_wready.value = 0
        self.ddr.S00_AXI_bvalid.value = 0
        self.ddr.S00_AXI_bresp.value = 0
        if RVY:
            self.ddr.ui_reset.value = 0

    async def monitor_freerun(self, stop_event: Event) -> None:
        """Count edges until the bounded driver ends, including during pauses."""
        while not stop_event.is_set():
            await First(
                RisingEdge(self.dut.freerun_clk_150),
                stop_event.wait(),
            )
            if stop_event.is_set():
                return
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
            self._saw_ready_this_hold = False
        elif self.check_polled_release:
            # Exact polled bound for HALF_PS sampling: 16 CPU/4 edges plus
            # 3 CPU edges (< 1 CPU/4 period). The first sample after lock can
            # miss 0 or 1 CPU/4 edge, so ready is 0 for edges < 15 and 1 for
            # edges >= 17. ReleaseMonitor enforces the exact 16 + 3 edges.
            if self.held is None:
                self.held = self.counts()
                self._saw_ready_this_hold = False
            edges = self.counts()[1] - self.held[1]
            if edges < 15:
                assert not ready, edges
            elif edges >= 17:
                assert ready, edges
            if ready and not self._saw_ready_this_hold:
                self._saw_ready_this_hold = True
                self.polled_first_ready.append(edges)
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

    async def acquire(self, monitor: ReleaseMonitor | None = None) -> None:
        """Exercise live output clocks before the fourth good reference edge."""
        before = self.counts()
        for _ in range(3):
            await self.cycle(False)
        assert self.counts()[0] > before[0] and self.counts()[1] > before[1]
        await self.cycle(True)
        for _ in range(240 if RVY else 12):
            await self.cycle(True)
            if monitor is not None:
                monitor.check_ok()
        assert self.ddr.cpu_aresetn.value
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

    async def sweep_ui_reset_phases(self, hz: int, monitor: ReleaseMonitor) -> None:
        """Sample all four CPU cycles in a divided period and both sides of an edge."""
        cpu_ps = round(1_000_000_000_000 / hz)
        div4_ps = round(4_000_000_000_000 / hz)
        offsets: list[tuple[str, int]] = [
            ("after_div4", 20),
            ("before_div4", div4_ps - 20),
        ]
        for quarter in range(4):
            offsets.append(
                (f"q{quarter}_early", quarter * cpu_ps + max(20, cpu_ps // 10))
            )
            offsets.append((f"q{quarter}_mid", quarter * cpu_ps + cpu_ps // 2))

        keep_clock = True

        async def run_ref() -> None:
            while keep_clock:
                await self.cycle(True)

        self.check_polled_release = False
        ref_task = cocotb.start_soon(run_ref())
        try:
            for label, delay_ps in offsets:
                before_releases = monitor.releases
                self.ddr.ui_reset.value = 1
                await Timer(1, unit="ns")
                assert not self.ddr.cpu_aresetn.value, label
                assert not self.dut.u_frost_subsystem.i_ddr_axi_rst_n.value, label
                assert not self.init.i_rst_n.value, label
                assert self.dut.cpu_clock_locked.value, label
                assert not self.ddr.sys_reset.value, label
                await RisingEdge(self.dut.divided_clock_by_4)
                await Timer(delay_ps, unit="ps")
                self.ddr.ui_reset.value = 0
                start_div4 = int(self.ddr.jtag_edges.value)
                while int(self.ddr.jtag_edges.value) - start_div4 < DIV4_HOLD_EDGES + 2:
                    await RisingEdge(self.dut.divided_clock_by_4)
                    monitor.check_ok()
                monitor.check_ok()
                assert monitor.releases == before_releases + 1, (
                    label,
                    monitor.releases,
                    before_releases,
                )
                assert self.ddr.cpu_aresetn.value, label
            for _ in range(4):
                await RisingEdge(self.dut.main_clock)
            assert self.init.i_rst_n.value
        finally:
            keep_clock = False
            await ref_task
            self.check_polled_release = True
            self.held = None


@cocotb.test(timeout_time=40, timeout_unit="us")
async def reference_loss_and_reset(dut: Any) -> None:
    """Acquire, lose the reference, reacquire, then reset with SYSCLK1 live."""
    hz = int(os.environ["VCU118_EXPECTED_HZ"])
    ref = Reference(dut)
    stop_event = Event()
    dut.sysclk1_300_p.value = 0
    dut.sysclk1_300_n.value = 1
    dut.cpu_reset.value = 1
    bg_tasks = [cocotb.start_soon(ref.monitor_freerun(stop_event))]
    await Timer(1, unit="ns")
    release_mon: ReleaseMonitor | None = None
    if RVY:
        release_mon = ReleaseMonitor(dut, stop_event)
        bg_tasks.append(cocotb.start_soon(release_mon.track_div4()))
        bg_tasks.append(cocotb.start_soon(release_mon.watch()))
    try:
        base = ref.counts()
        for _ in range(8):
            await ref.cycle(False)
        cpu, divided, free = ref.counts()
        assert (cpu, divided) == base[:2]
        assert free - base[2] == 4
        dut.cpu_reset.value = 0
        await ref.acquire(release_mon)
        await ref.measure(hz)

        if release_mon is not None:
            await ref.sweep_ui_reset_phases(hz, release_mon)

        # Leave SW5 released. A missing input must drop lock on its own.
        await Timer(8, unit="ns")
        await ref.stopped()
        await ref.acquire(release_mon)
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
        await ref.acquire(release_mon)
        await ref.measure(hz)

        # A button pulse entirely inside a reference gap cannot itself relock.
        await Timer(8, unit="ns")
        dut.cpu_reset.value = 1
        await ref.stopped()
        dut.cpu_reset.value = 0
        await Timer(8, unit="ns")
        ref.check(False)
        await ref.acquire(release_mon)
        await ref.measure(hz)

        if release_mon is not None:
            release_mon.check_ok()
            assert release_mon.releases == 14, release_mon.releases
            dut._log.info(
                "RVY release checks (%d): exact=%s polled_first=%s",
                release_mon.releases,
                release_mon.observed,
                ref.polled_first_ready,
            )
    finally:
        stop_event.set()
        for task in bg_tasks:
            await task
