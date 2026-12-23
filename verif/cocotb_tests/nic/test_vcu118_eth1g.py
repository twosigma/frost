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


"""Drive the VCU118 management pad and the PCS pins through the production wrapper."""

from itertools import product
from types import SimpleNamespace
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer, ValueChange
from cocotb.utils import get_sim_time
import pytest

from cocotb_tests.nic.test_vcu118_phy_mdio import Dp83867, REG_BMCR, REG_PHYCR

DIV_NS = 20
RESET_CLOCKS = (1 << 20) + 1
SETTLE_CLOCKS = (1 << 17) + 2
MDC_BITS = 65  # One leading high bit before a 64-bit Clause 22 frame
GOOD = 0x1083  # Full duplex, PHY link, synchronization and link status
READY_EDGES = 3  # Two synchronizer stages and the flop driving clock-ready


async def _transitions(pin: Any, changes: list[tuple[int, int]]) -> None:
    while True:
        await ValueChange(pin)
        changes.append((int(get_sim_time("ns")), int(pin.value)))


async def _transactions(dut: Any, phy: Dp83867, count: int) -> None:
    """Step the existing PHY at each rising MDC edge, with real pad ownership."""
    pad = dut.u_eth1g.u_mdio_iobuf
    for _ in range(count * MDC_BITS):
        await RisingEdge(dut.o_phy_mdc)
        assert dut.o_phy_rst_n.value
        if phy.phy_drives:
            assert pad.T.value and int(dut.io_phy_mdio.value) == phy.phy_out
        phy.rising()
        pad.phy_bit.value = phy.phy_out if phy.phy_drives else 1
    await FallingEdge(dut.o_phy_mdc)


def _check_symbol(
    word: int, valid: bool, status: int, symbol: int, enable: bool
) -> None:
    assert valid == enable, "GMII clock enable"
    assert word == (status << 10) | symbol, "GMII status, error, DV and byte"


class Port:
    """Compare both directions at the NIC subsystem and the external PCS."""

    def __init__(self, dut: Any) -> None:
        """Keep management, recovered clock, and GMII controls independent."""
        self.pcs = dut.u_eth1g.u_pcs_pma_1g
        self.nic = dut.u_frost_subsystem
        self.pcs.clk125_out.value = 0
        self.pcs.rst_125_out.value = 1
        self.pcs.tx_locked.value = self.pcs.rx_locked.value = 0
        self.pcs.status_vector_0.value = 0
        self.pcs.sgmii_clk_en_0.value = 0
        self.nic.o_nic_1g_phy_ctrl.value = 0
        self.nic.o_nic_1g_phy_diag_ack.value = 0
        self.nic.o_nic_1g_tx_raw_valid.value = 0
        self.nic.o_nic_1g_tx_raw_data.value = 0
        self.ready = False

    def clock_ok(self) -> bool:
        """Read the level shared by both clock-ready pins and GT reset done."""
        n = self.nic
        level = bool(n.i_nic_1g_tx_clk_ok.value)
        assert bool(n.i_nic_1g_rx_clk_ok.value) == level
        assert bool(int(n.i_nic_1g_phy_status.value) & 2) == level
        return level

    async def readiness(self, div4: Any, tx: int, rx: int, reset: int) -> None:
        """Change the PCS levels and hold clk125_out while CPU/4 samples them."""
        p, held = self.pcs, self.clock_ok()
        await FallingEdge(div4)
        p.tx_locked.value, p.rx_locked.value, p.rst_125_out.value = tx, rx, reset
        await Timer(1, unit="ns")
        # Raw RX lock bypasses the qualification, so software sees it at once.
        assert bool(int(self.nic.i_nic_1g_phy_status.value) & 4) == bool(rx)
        for _ in range(READY_EDGES - 1):
            assert self.clock_ok() == held
            await RisingEdge(div4)
            await Timer(1, unit="ns")
        assert self.clock_ok() == held
        await RisingEdge(div4)
        await Timer(1, unit="ns")
        assert not p.clk125_out.value

    async def cycle(
        self,
        status: int,
        symbol: int,
        enable: bool,
        *,
        clock_ok: bool,
        ready: bool,
    ) -> int | None:
        """Sample the offered byte before the edge, then check registered link."""
        p, n = self.pcs, self.nic
        sent = symbol ^ 0x3A5
        n.o_nic_1g_tx_raw_data.value = (0xDBEF << 48) | sent
        n.o_nic_1g_tx_raw_valid.value = int(not enable)
        p.status_vector_0.value = status
        p.gmii_rxd_0.value = symbol & 255
        p.gmii_rx_dv_0.value = (symbol >> 8) & 1
        p.gmii_rx_er_0.value = (symbol >> 9) & 1
        p.sgmii_clk_en_0.value = int(enable)
        await Timer(3, unit="ns")
        assert not n.i_nic_1g_tx_clk.value and not n.i_nic_1g_rx_clk.value
        assert (
            bool(n.i_nic_1g_tx_clk_ok.value)
            == bool(n.i_nic_1g_rx_clk_ok.value)
            == clock_ok
        )
        assert bool(n.i_nic_1g_rx_signal_ok.value) == self.ready
        expected = (
            9
            | (clock_ok << 1)
            | (int(p.rx_locked.value) << 2)
            | (int(not status & 2) << 4)
        )
        assert int(n.i_nic_1g_phy_status.value) == expected
        speed = (status >> 10) & 3
        assert bool(p.speed_is_100_0.value) == (speed == 1)
        assert bool(p.speed_is_10_100_0.value) == (speed != 2)
        assert int(p.an_adv_config_vector_0.value) == 0xD801
        assert int(p.gmii_txd_0.value) == sent & 255
        assert int(p.gmii_tx_en_0.value) == (sent >> 8) & 1
        assert int(p.gmii_tx_er_0.value) == (sent >> 9) & 1
        word, valid = (
            int(n.i_nic_1g_rx_raw_data.value),
            bool(n.i_nic_1g_rx_raw_valid.value),
        )
        _check_symbol(word, valid, status, symbol, enable)
        p.clk125_out.value = 1
        await Timer(4, unit="ns")
        assert n.i_nic_1g_tx_clk.value and n.i_nic_1g_rx_clk.value
        assert bool(n.i_nic_1g_rx_signal_ok.value) == ready
        self.ready = ready
        p.clk125_out.value = 0
        await Timer(1, unit="ns")
        return word & 0x3FF if valid else None


@cocotb.test(timeout_time=200, timeout_unit="ms")
async def bootstrap_and_traffic(dut: Any) -> None:
    """Check pad bootstrap, clock gates, enabled bytes and link loss during DV."""
    port = Port(dut)
    p, n, clk = port.pcs, port.nic, dut.u_clock_gen
    dut.cpu_reset.value = 1
    clk.o_locked.value = 0
    management = Clock(clk.o_clk_div4, DIV_NS, "ns", impl="gpi", set_action=Immediate)
    management.start(start_high=False)
    await ClockCycles(clk.o_clk_div4, 6)
    # Synchronously clear vcu118_sgmii_link.o_ready and flush u_loop_125_sync
    # after u_ctrl_div4_sync settles so time-0 --x-initial-edge cannot leave
    # randomized PCS state latched while rst_125_out was low before Port init.
    for _ in range(2):
        await Timer(1, unit="ns")
        p.clk125_out.value = 1
        await Timer(1, unit="ns")
        p.clk125_out.value = 0
    await FallingEdge(clk.o_clk_div4)
    assert not dut.o_phy_rst_n.value and p.reset.value
    resets: list[tuple[int, int]] = []
    cocotb.start_soon(_transitions(p.reset, resets))
    clk.o_locked.value = 1
    dut.cpu_reset.value = 0
    first = int(get_sim_time("ns")) + 2 * DIV_NS + DIV_NS // 2
    await RisingEdge(dut.o_phy_rst_n)
    assert int(get_sim_time("ns")) == first + (RESET_CLOCKS - 1) * DIV_NS
    assert not dut.o_phy_mdc.value and p.reset.value

    # The PHY sees pad transactions, never a forced init-done level.
    pad = dut.u_eth1g.u_mdio_iobuf
    phy = Dp83867(SimpleNamespace(o_mdio_t=pad.T, o_mdio_o=dut.io_phy_mdio))
    phy.recr = 0xD25B
    await _transactions(dut, phy, 14)
    last_write = first + (2 * RESET_CLOCKS + 14 * (1 + MDC_BITS * 32) - 1) * DIV_NS
    assert int(get_sim_time("ns")) == last_write
    assert phy.direct == {REG_PHYCR: 0x5848, REG_BMCR: 0x1340}
    assert (phy.ext[0x31], phy.ext[0xD3], phy.ext[0x16F]) == (0x70, 0x4000, 0x15)
    assert p.reset.value and not resets

    # Sweep all four independent indications on both sides of completion.
    # The final combination keeps both locks and CE high across PCS release.
    div4 = clk.o_clk_div4
    levels: list[tuple[int, int]] = []
    cocotb.start_soon(_transitions(n.i_nic_1g_tx_clk_ok, levels))
    for configured in (False, True):
        if configured:
            await FallingEdge(p.reset)
            await Timer(1, unit="ns")
            finished = last_write + SETTLE_CLOCKS * DIV_NS
            assert resets == [(finished, 0)]
            # The next edge combines completed setup with the held levels.
            assert not port.clock_ok() and not levels
            await RisingEdge(div4)
            await Timer(1, unit="ns")
            assert port.clock_ok() and levels == [(finished + DIV_NS, 1)]
        for tx, rx, reset, ce in product((0, 1), (0, 1), (1, 0), (False, True)):
            await port.readiness(div4, tx, rx, reset)
            await port.cycle(
                0,
                0x255,
                ce,
                clock_ok=bool(configured and tx and rx and not reset),
                ready=False,
            )
            assert bool(p.reset.value) != configured

    # Lose each source alone, then restore it. The PCS clock stays stopped.
    for tx, rx, reset in ((0, 1, 0), (1, 0, 0), (1, 1, 1)):
        for lost in (True, False):
            await port.readiness(div4, *((tx, rx, reset) if lost else (1, 1, 0)))
            assert port.clock_ok() != lost
    # A reset of 40 ns, five PCS clocks, spans two CPU/4 edges at any phase.
    for phase in (1, 9, 11, 19):
        await FallingEdge(div4)
        await Timer(phase, unit="ns")
        start = len(levels)
        p.rst_125_out.value = 1
        await Timer(40, unit="ns")
        p.rst_125_out.value = 0
        await ClockCycles(div4, READY_EDGES + 1)
        await Timer(1, unit="ns")
        (fell, low), (rose, high) = levels[start:]
        assert (low, high) == (0, 1) and rose - fell == 2 * DIV_NS
    # Every change leaves the CPU/4 flop, never the PCS inputs.
    assert all((when - finished) % DIV_NS == 0 for when, _ in levels)

    # Insert changing poison bytes between qualified bytes. Drop sync in
    # the middle of DV, including between byte enables at the slower rates.
    frame = [0x155] * 7 + [0x1D5] + [0x100 | ((37 * i) & 255) for i in range(64)]
    frame[50] |= 0x200
    frame.append(0)
    for speed, period in ((2, 1), (1, 10), (0, 100)):
        observed = []
        for tick in range(period * len(frame)):
            index, phase = divmod(tick, period)
            up = not (24 * period - period // 2 <= tick < 36 * period)
            status = (speed << 10) | (GOOD if up else GOOD & ~2)
            byte = await port.cycle(
                status,
                frame[index] if not phase else (tick ^ 0x37B) & 0x3FF,
                phase == 0,
                clock_ok=True,
                ready=up,
            )
            if byte is not None:
                observed.append(byte)
        assert observed == frame
    with pytest.raises(AssertionError, match="GMII clock enable"):
        _check_symbol(0, True, 0, 0, False)

    # Verify a complete read and clear through the pad and board diagnostic pins.
    await _transactions(dut, phy, 2)
    await ClockCycles(clk.o_clk_div4, 3)
    assert phy.reads == [("recr", 0xD25B)] and phy.recr == 0
    assert int(n.i_nic_1g_phy_diag.value) == (1 << 32) | 0xD25B
    n.o_nic_1g_phy_diag_ack.value = 1

    # PHY_CTRL takes two management edges, then two more samples to
    # synchronize loopback into the recovered domain before the link flop.
    for ctrl in (3, 2, 0):
        await FallingEdge(clk.o_clk_div4)
        old = int(p.configuration_vector_0.value), int(p.reset.value)
        n.o_nic_1g_phy_ctrl.value = ctrl
        await FallingEdge(clk.o_clk_div4)
        assert (int(p.configuration_vector_0.value), int(p.reset.value)) == old
        await FallingEdge(clk.o_clk_div4)
        assert int(p.configuration_vector_0.value) == old[0]
        assert bool(p.reset.value) == bool(ctrl & 1)
        assert dut.o_phy_rst_n.value
        # The PCS clock runs three edges before CPU/4 takes its second.
        held = port.clock_ok()
        p.rst_125_out.value = ctrl & 1
        for edge in range(3):
            ready = ctrl == 2 or (ctrl == 0 and edge < 2)
            await port.cycle(0, 0, True, clock_ok=held, ready=ready)
            assert int(p.configuration_vector_0.value) == (
                old[0] if edge == 0 else 0x10 | (ctrl & 2)
            )
        await ClockCycles(div4, READY_EDGES - 1)
        await Timer(1, unit="ns")
        assert port.clock_ok() == (not ctrl & 1)

    # Interrupt a completed bootstrap entirely between management edges.
    # Repeat the pad transcript so each case starts from a live sequencer.
    for button in (0, 1):
        await FallingEdge(clk.o_clk_div4)
        management.stop()
        assert dut.o_phy_rst_n.value and not p.reset.value
        await Timer(1, unit="ns")
        dut.cpu_reset.value = button
        clk.o_locked.value = 0
        await Timer(4 * DIV_NS, unit="ns")
        dut.cpu_reset.value = 0
        clk.o_locked.value = 1
        await Timer(4 * DIV_NS - 1, unit="ns")
        assert not clk.o_clk_div4.value
        management.start(start_high=False)
        await FallingEdge(clk.o_clk_div4)
        assert not dut.o_phy_rst_n.value and p.reset.value
        await FallingEdge(clk.o_clk_div4)
        assert not port.clock_ok()
        await RisingEdge(dut.o_phy_rst_n)
        phy = Dp83867(SimpleNamespace(o_mdio_t=pad.T, o_mdio_o=dut.io_phy_mdio))
        await _transactions(dut, phy, 14)
        assert phy.direct == {REG_PHYCR: 0x5848, REG_BMCR: 0x1340}
        assert (phy.ext[0x31], phy.ext[0xD3], phy.ext[0x16F]) == (0x70, 0x4000, 0x15)
        assert p.reset.value
        await FallingEdge(p.reset)

    dut.cpu_reset.value = 1
    await FallingEdge(clk.o_clk_div4)
    await FallingEdge(clk.o_clk_div4)
    assert not dut.o_phy_rst_n.value and p.reset.value
    await FallingEdge(clk.o_clk_div4)
    # A stale PCS status is independent of clock availability until the
    # recovered-domain reset arrives.
    await port.cycle(GOOD, 0x199, False, clock_ok=False, ready=True)
    p.rst_125_out.value = 1
    await port.cycle(GOOD, 0x199, True, clock_ok=False, ready=False)
    dut._log.info(
        "14 init writes, RECR read/clear, %d enabled GMII symbols", 3 * len(frame)
    )
