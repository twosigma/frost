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


"""Exercise the X3 clock supervisor through its generated wizard ports."""

import os
from typing import Any

import cocotb
from cocotb.triggers import Timer
import pytest

TIMEOUT = 24
PULSE = 5
QUARTER_PS = 776


def check_requests(observed: list[int], starts: list[int]) -> None:
    """Require exactly the requested intervals, with no early or extra pulses."""
    expected = [cycle for start in starts for cycle in range(start, start + PULSE)]
    assert observed == expected, ("reset-all cycles", observed, expected)


class Clocks:
    """Score the board inputs against the wizard pins and DDR clock consumers."""

    def __init__(self, dut: Any) -> None:
        """Start with the reference pins low and the wizard uncalibrated."""
        self.dut = dut
        self.wiz = dut.gen_gty_cpu_clock.cpu_clock_source.u_wiz
        self.ddr = dut.ddr_subsystem
        self.div = int(os.environ["X3_EXPECTED_DIV"])
        self.cycle = self.tx = self.cpu = self.div4 = self.ready_edges = 0
        self.freerun_phase: bool | None = None
        self.requests: list[int] = []
        dut.i_nic_refclk_p.value = dut.i_sysclk_p.value = 0
        dut.i_nic_refclk_n.value = dut.i_sysclk_n.value = 1
        self.wiz.gtpowergood_out.value = 0
        self.wiz.prgdiv_done.value = self.wiz.calibrated.value = 0
        # Start high so start() always produces a real 1 -> 0 falling edge.
        self.wiz.complete.value = 1
        # Keep the stubbed DDR controller quiet during clock supervision tests.
        self.ddr.ui_reset.value = 0
        self.ddr.mem_ok.value = 0

    async def _raise_sysclk(self) -> bool:
        """Raise SYSCLK and check strict free-running divider alternation."""
        self.dut.i_sysclk_p.value = 1
        self.dut.i_sysclk_n.value = 0
        await Timer(QUARTER_PS, unit="ps")
        freerun = bool(self.wiz.gtwiz_reset_clk_freerun_in.value)
        if self.freerun_phase is None:
            self.freerun_phase = freerun
        else:
            self.freerun_phase = not self.freerun_phase
            assert freerun == self.freerun_phase
        assert bool(self.wiz.drpclk_in.value) == freerun
        return freerun

    async def start(self) -> None:
        """Clear time-0 random state and align to a free-running falling edge."""
        # Let any time-0 TXOUTCLK pulse scheduled by the wizard stub finish, then
        # force a real complete 1 -> 0 edge so tx_done cannot remain latched high.
        await Timer(2, unit="ns")
        self.wiz.complete.value = 0
        await Timer(1, unit="ps")
        # Flush drpclk, u_status_sync, userclk_clear_q, and any spurious
        # startup S_RUN/S_RESET drain, ending just after a falling edge.
        freerun = False
        for _ in range(2 * (PULSE + 6)):
            freerun = await self._raise_sysclk()
            await Timer(QUARTER_PS, unit="ps")
            self.dut.i_sysclk_p.value = 0
            self.dut.i_sysclk_n.value = 1
            await Timer(2 * QUARTER_PS, unit="ps")
        if freerun:
            freerun = await self._raise_sysclk()
            await Timer(QUARTER_PS, unit="ps")
            self.dut.i_sysclk_p.value = 0
            self.dut.i_sysclk_n.value = 1
            await Timer(2 * QUARTER_PS, unit="ps")
            assert not freerun
        assert not self.wiz.txoutclk_out.value
        assert not self.wiz.gtwiz_reset_tx_done_out.value
        assert self.wiz.gtwiz_userclk_tx_reset_in.value
        assert not self.wiz.gtwiz_reset_all_in.value
        assert not self.dut.cpu_clock_locked.value
        self.cpu = int(self.ddr.cpu_edges.value)
        self.div4 = int(self.ddr.jtag_edges.value)

    def check(self, enabled: bool, tx_high: bool) -> None:
        """Check every TX half-cycle, including gated and stopped intervals."""
        wiz = self.wiz
        assert bool(wiz.txoutclk_out.value) == tx_high
        assert bool(wiz.gtwiz_userclk_tx_reset_in.value) != enabled
        usr = tx_high and enabled
        assert bool(wiz.txusrclk_in.value) == bool(wiz.txusrclk2_in.value) == usr
        assert bool(wiz.rxusrclk_in.value) == bool(wiz.rxusrclk2_in.value) == usr
        assert bool(wiz.gtwiz_userclk_tx_active_in.value) == (self.tx >= 2)
        assert bool(wiz.gtwiz_userclk_rx_active_in.value) == (self.tx >= 2)
        if not enabled:
            assert not self.ddr.cpu_clk.value and not self.ddr.jtag_clk.value
        assert int(self.ddr.cpu_edges.value) == self.cpu, (self.cycle, self.tx)
        assert int(self.ddr.jtag_edges.value) == self.div4, (self.cycle, self.tx)
        assert bool(self.dut.cpu_clock_locked.value) == (self.ready_edges >= 2), (
            self.cycle,
            self.tx,
            self.ready_edges,
        )

    async def advance(
        self,
        count: int,
        *,
        enabled: bool = False,
        run: bool = False,
        stopped: bool = False,
    ) -> None:
        """Step free-running cycles with two offset TX pulses each, or none.

        Scale SYSCLK to the TX period to exercise exact edge order without
        simultaneous transitions. The supervisor's timers count edges.
        """
        for _ in range(count):
            self.cycle += 1
            if not enabled:
                self.tx = 0
            if not run:
                self.ready_edges = 0
            for rising in (True, False):
                # Two board reference edges per supervisor period. Keep the
                # domains staggered so each CDC sample has an unambiguous age.
                freerun = await self._raise_sysclk()
                assert freerun == rising
                if rising:
                    request = bool(self.wiz.gtwiz_reset_all_in.value)
                    if request:
                        self.requests.append(self.cycle)
                self.check(enabled, False)
                if not stopped:
                    self.dut.i_nic_refclk_p.value = int(rising)
                    self.dut.i_nic_refclk_n.value = int(not rising)
                    if enabled:
                        cpu_edge = self.tx % self.div == 0
                        self.cpu += cpu_edge
                        self.div4 += self.tx % (4 * self.div) == 0
                        if cpu_edge and run:
                            self.ready_edges += 1
                        self.tx += 1
                await Timer(QUARTER_PS, unit="ps")
                self.check(enabled, not stopped)
                self.dut.i_sysclk_p.value = 0
                self.dut.i_sysclk_n.value = 1
                await Timer(2 * QUARTER_PS, unit="ps")
                self.check(enabled, False)
                assert bool(self.wiz.gtwiz_reset_all_in.value) == request

    async def complete_and_run(self) -> None:
        """Launch a fresh completion and run long enough to release the DDR fabric."""
        assert not self.wiz.gtwiz_reset_tx_done_out.value
        self.wiz.complete.value = 1
        await self.advance(1, enabled=True)
        assert self.wiz.gtwiz_reset_tx_done_out.value
        # Two free-running samples, then supervisor acceptance. Check lock
        # on both sides of *each* of the next two CPU rising edges.
        await self.advance(2, enabled=True)
        await self.advance(160, enabled=True, run=True)
        assert self.dut.cpu_clock_locked.value
        assert not self.ddr.sys_reset.value and self.ddr.cpu_aresetn.value


@cocotb.test(timeout_time=10, timeout_unit="us")
async def timeout_and_run_loss(dut: Any) -> None:
    """Delay both calibration orders, reject stale done, interrupt RUN and retry."""
    clocks = Clocks(dut)
    wiz = clocks.wiz
    await clocks.start()
    wiz.prgdiv_done.value = 1
    await clocks.advance(TIMEOUT + 4)
    assert not clocks.requests
    wiz.gtpowergood_out.value = 1
    # Two synchronizer edges, then the full timeout before reset-all.
    first = clocks.cycle + 2 + TIMEOUT + 1
    await clocks.advance(2 + TIMEOUT + PULSE)
    check_requests(clocks.requests, [first])
    # Calibrated CPLL without divider completion must also hold clear.
    wiz.prgdiv_done.value = 0
    wiz.calibrated.value = 1
    second = first + PULSE + 1 + TIMEOUT
    await clocks.advance(1 + TIMEOUT)

    # Complete late *during* the second request. A high level through
    # release must not count as a fresh completion in WAIT.
    wiz.prgdiv_done.value = 1
    await clocks.advance(1)
    await clocks.advance(1, enabled=True)
    wiz.complete.value = 1
    await clocks.advance(PULSE - 2, enabled=True)
    assert wiz.gtwiz_reset_tx_done_out.value
    await clocks.advance(5, enabled=True)
    check_requests(clocks.requests, [first, second])
    wiz.complete.value = 0
    await clocks.advance(3, enabled=True)
    await clocks.complete_and_run()

    # Lose completion while TXOUTCLK is stopped. Lock must fall without
    # another CPU edge, on the free-running edge that clears the buffers.
    wiz.complete.value = 0
    wiz.calibrated.value = 0
    loss = clocks.cycle + 3
    await clocks.advance(1, enabled=True, run=True, stopped=True)
    await clocks.advance(1 + PULSE, stopped=True)
    assert clocks.ddr.sys_reset.value and not clocks.ddr.cpu_aresetn.value
    wiz.calibrated.value = 1
    await clocks.advance(1)
    await clocks.advance(2, enabled=True)
    await clocks.complete_and_run()

    # Lose only the calibrated lock for a while. The buffers stop, so lock
    # must fall with them although completion stays high. Both return on the
    # same free-running edge without a reset request.
    wiz.calibrated.value = 0
    await clocks.advance(1, enabled=True, run=True)
    await clocks.advance(4)
    assert clocks.ddr.sys_reset.value and not clocks.ddr.cpu_aresetn.value
    wiz.calibrated.value = 1
    await clocks.advance(1)
    await clocks.advance(160, enabled=True, run=True)
    assert wiz.gtwiz_reset_tx_done_out.value and dut.cpu_clock_locked.value
    assert not clocks.ddr.sys_reset.value and clocks.ddr.cpu_aresetn.value

    # A helper-only interruption leaves the calibrated buffers running.
    # It must still reset the fabric and require a new synchronized lock.
    wiz.complete.value = 0
    live_loss = clocks.cycle + 3
    await clocks.advance(2, enabled=True, run=True)
    await clocks.advance(PULSE, enabled=True)
    assert clocks.ddr.sys_reset.value and not clocks.ddr.cpu_aresetn.value
    await clocks.advance(2, enabled=True)
    await clocks.complete_and_run()
    starts = [first, second, loss, live_loss]
    check_requests(clocks.requests, starts)
    dut._log.info(
        "reset-all at %s, %d CPU and %d CPU/4 edges",
        clocks.requests,
        clocks.cpu,
        clocks.div4,
    )
    with pytest.raises(AssertionError, match="reset-all cycles"):
        check_requests(clocks.requests[:-1], starts)
