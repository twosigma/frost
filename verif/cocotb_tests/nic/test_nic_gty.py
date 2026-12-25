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


"""Loop the board wizard's sampled TX pins back to its independently clocked RX pins."""

from collections import deque
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    ReadOnly,
    RisingEdge,
    Timer,
    ValueChange,
)
from cocotb.utils import get_sim_time
import pytest

FREE_PS = 8_000
MS = 150_000
PULSE = 16
MASK = (1 << 64) - 1


def _check_word(actual: int, expected: int) -> None:
    assert actual == expected, f"GTY word {actual:016x} != {expected:016x}"


def _stream() -> list[int]:
    # Pack sync headers across raw word boundaries, including a split
    # across bit 63 when the receive alignment changes by one bit.
    rng = random.Random(0x66B)
    blocks = sum(
        ((rng.getrandbits(64) << 2) | (1 + i % 2)) << (66 * i) for i in range(64)
    )
    return [1 << i for i in range(64)] + [
        (blocks >> (64 * i)) & MASK for i in range(66)
    ]


async def _record(pin: Any, edges: list[tuple[int, int]]) -> None:
    while True:
        await ValueChange(pin)
        edges.append((int(get_sim_time("ps")), int(pin.value)))


async def _after(time_ps: int) -> None:
    await Timer(time_ps + 1 - int(get_sim_time("ps")), unit="ps")


class Link:
    """Drive only external IP and subsystem pins on the selected board."""

    def __init__(self, board: Any) -> None:
        """Connect the common wizard port model and the NIC-facing observers."""
        self.x3 = hasattr(board, "nic_transceiver")
        self.board = board
        self.core = board.subsystem if self.x3 else board.u_frost_subsystem
        wiz = (board.nic_transceiver if self.x3 else board.u_nic_gty).u_wiz
        self.wiz = wiz
        self.free = wiz.gtwiz_reset_clk_freerun_in
        self.tx = wiz.gtwiz_userclk_tx_usrclk2_out
        self.rx = wiz.gtwiz_userclk_rx_usrclk2_out
        self.pins = {
            "tx": self.core.i_nic_tx_clk_ok,
            "rx": self.core.i_nic_rx_clk_ok,
            "loop": wiz.loopback_in,
            "all": wiz.gtwiz_reset_all_in,
            "datapath": wiz.gtwiz_reset_rx_datapath_in,
            "pcs": wiz.rxpcsreset_in,
        }
        self.edges: dict[str, list[tuple[int, int]]] = {key: [] for key in self.pins}
        self.expected: dict[str, list[tuple[int, int]]] = {key: [] for key in self.pins}

    async def start(self) -> None:
        """Apply staggered free, TX and recovered RX clocks and sequence power-up."""
        w = self.wiz
        self.core.o_nic_phy_ctrl.value = 0
        self.core.o_nic_rx_block_lock.value = 1
        self.core.o_nic_tx_raw_data.value = self.core.o_nic_tx_raw_valid.value = 0
        w.gtpowergood_out.value = w.qpll0lock_out.value = 0
        w.gtwiz_reset_tx_done_out.value = w.gtwiz_reset_rx_done_out.value = 0
        w.txprgdivresetdone_out.value = w.rxpmaresetdone_out.value = 0
        w.rxresetdone_out.value = 0
        w.gtwiz_userclk_tx_active_out.value = w.gtwiz_userclk_rx_active_out.value = 0
        w.gtwiz_userdata_rx_out.value = 0
        if self.x3:
            clock, period = self.board.i_sysclk_p, FREE_PS // 2
            ref = self.board.i_nic_refclk_p
        else:
            clock, period = self.board.u_clock_gen.o_clk_freerun_150, FREE_PS
            ref = self.board.i_qsfp1_refclk_p
        ref.value = 0
        for pin, ps in ((clock, period), (self.tx, 6100), (self.rx, 6290)):
            await Timer(3, unit="ps")
            self.rx_clock = Clock(pin, ps, "ps", impl="gpi", set_action=Immediate)
            self.rx_clock.start(start_high=False)
        # Allow the unreset pin synchronizers to flush and any spurious
        # startup drain to return to power-up before enabling the helper.
        await Timer((MS + 8) * FREE_PS, unit="ps")
        assert not w.gtrefclk00_in.value
        ref.value = 1
        await FallingEdge(self.free)
        assert w.gtrefclk00_in.value
        assert w.gtwiz_userclk_tx_reset_in.value and w.gtwiz_userclk_rx_reset_in.value
        for key, signal in self.pins.items():
            assert not signal.value, key
            cocotb.start_soon(_record(signal, self.edges[key]))
        w.gtpowergood_out.value = w.qpll0lock_out.value = 1
        w.txprgdivresetdone_out.value = w.gtwiz_userclk_tx_active_out.value = 1
        await ClockCycles(self.free, 6)
        assert (
            not w.gtwiz_userclk_tx_reset_in.value and w.gtwiz_userclk_rx_reset_in.value
        )
        await FallingEdge(self.free)
        w.rxpmaresetdone_out.value = w.gtwiz_userclk_rx_active_out.value = 1
        w.gtwiz_reset_tx_done_out.value = 1
        await ClockCycles(self.free, 5)
        assert not w.gtwiz_userclk_rx_reset_in.value
        assert int(self.core.i_nic_phy_status.value) == 0b01000
        assert not self.core.i_nic_rx_signal_ok.value

    async def transmit(self, words: list[int], wire: deque[int]) -> None:
        """Serialize the wizard input sampled on TX edges, including invalid cycles."""
        tx = self.core.o_nic_tx_raw_data
        user = self.wiz.gtwiz_userdata_tx_in
        previous = int(user.value)
        for index, word in enumerate([*words, 0]):
            await FallingEdge(self.tx)
            tx.value = word
            self.core.o_nic_tx_raw_valid.value = int(index % 7 != 0)
            await Timer(1, unit="ps")
            assert not self.core.i_nic_tx_clk.value
            _check_word(int(user.value), previous)
            await RisingEdge(self.tx)
            sample = int(user.value)
            _check_word(sample, previous)
            if index:
                wire.extend((sample >> bit) & 1 for bit in range(64))
            await ReadOnly()
            assert self.core.i_nic_tx_clk.value
            _check_word(int(user.value), word)
            previous = word

    async def receive(self, wire: deque[int], expected: int, enabled: bool) -> None:
        """Present one raw RX word and require exactly one sampling register."""
        raw = self.core.i_nic_rx_raw_data
        await FallingEdge(self.rx)
        previous = int(raw.value)
        assert len(wire) >= 64, "digital cable underflow"
        self.wiz.gtwiz_userdata_rx_out.value = sum(
            wire.popleft() << i for i in range(64)
        )
        await Timer(1, unit="ps")
        assert not self.core.i_nic_rx_clk.value
        _check_word(int(raw.value), previous)
        await RisingEdge(self.rx)
        await ReadOnly()
        assert self.core.i_nic_rx_clk.value and self.core.i_nic_rx_raw_valid.value
        assert bool(self.core.i_nic_rx_signal_ok.value) == enabled
        _check_word(int(raw.value), expected)

    async def traffic(self, *, enabled: bool, mode: int) -> None:
        """Replay walking bits and genuine 66-bit boundaries through two slips."""
        assert int(self.wiz.loopback_in.value) == mode
        assert not self.wiz.txpolarity_in.value and not self.wiz.rxpolarity_in.value
        words = _stream()
        # Keep TX slightly ahead, as the recovered clock is slower. This
        # cable drops bits on the wire. The wrapper has no bitslip input.
        wire: deque[int] = deque()
        sender = cocotb.start_soon(self.transmit(words, wire))
        await ClockCycles(self.tx, 5)
        expected = sum(word << (64 * i) for i, word in enumerate(words))
        for index in range(len(words) - 1):
            if index in (64, 98):
                # The soft PCS reports loss and reacquisition of alignment.
                await Timer(1, unit="ps")
                self.core.o_nic_rx_block_lock.value = int(index == 98)
                for _ in range(1 if index == 64 else 63):
                    wire.popleft()
            offset = 0 if index < 64 else 1 if index < 98 else 64
            await self.receive(
                wire, (expected >> (index * 64 + offset)) & MASK, enabled
            )
        await sender
        assert not wire

    async def relock(self, *, both: bool, marker: int) -> None:
        """Align a fresh data block with the first receive permission after reset."""
        wire: deque[int] = deque()
        block = (marker << 2) | 1
        await self.transmit([block & MASK, block >> 64], wire)
        await FallingEdge(self.free)
        self.wiz.rxresetdone_out.value = self.wiz.gtwiz_reset_rx_done_out.value = 1
        # Two synchronization stages and one decision edge. After that the
        # fifth RX edge (two to release the inhibit, two to sample it, one
        # output) must carry this header.
        run = int(get_sim_time("ps")) + FREE_PS * 5 // 2
        ok = run + (MS + 1) * FREE_PS
        self.expected["rx"].append((ok, 1))
        if both:
            self.expected["tx"].append((ok, 1))
        await _after(run)
        assert int(self.core.i_nic_phy_status.value) == 0b01110
        for _ in range(4):
            await RisingEdge(self.rx)
            await ReadOnly()
            assert not self.core.i_nic_rx_signal_ok.value
        await self.receive(wire, block & MASK, True)
        await self.receive(wire, block >> 64, True)
        await _after(ok)
        assert self.edges == self.expected

    async def loss_while_stopped(self) -> None:
        """Lose completion briefly with RX stopped. Require clock OK to fall at once."""
        await FallingEdge(self.rx)
        self.rx_clock.stop()
        # The supervisor samples on rising edges, so it misses this pulse.
        await FallingEdge(self.free)
        lost = int(get_sim_time("ps"))
        self.expected["rx"].append((lost, 0))
        self.wiz.gtwiz_reset_rx_done_out.value = 0
        await Timer(100, unit="ps")
        assert not self.pins["rx"].value, "clock OK waited for a clock edge"
        self.wiz.gtwiz_reset_rx_done_out.value = 1
        await ClockCycles(self.free, 8)
        assert self.core.i_nic_rx_signal_ok.value, "signal OK moved without an RX clock"
        self.rx_clock.start(start_high=False)
        seen = []
        for _ in range(6):
            await RisingEdge(self.rx)
            await ReadOnly()
            seen.append(int(self.core.i_nic_rx_signal_ok.value))
        assert seen == [1, 1, 0, 0, 1, 1], seen
        assert self.edges == self.expected
        # Two edges release the captured loss. Then the whole stretch runs.
        ok = lost + FREE_PS // 2 + (MS + 2) * FREE_PS
        self.expected["rx"].append((ok, 1))
        await _after(ok)
        assert self.edges == self.expected

    async def reset(self, *, both: bool) -> None:
        """Request a loopback change or held PHY reset and check the wizard pulse."""
        await FallingEdge(self.free)
        self.core.o_nic_phy_ctrl.value = 1 if both else 2
        drain = int(get_sim_time("ps")) + FREE_PS * 5 // 2
        mode_change = drain + MS * FREE_PS
        request = mode_change + (0 if both else PULSE * FREE_PS)
        self.expected["rx"].append((drain + FREE_PS, 0))
        self.expected["loop"].append((mode_change, 0 if both else 2))
        if both:
            self.expected["tx"].append((drain + FREE_PS, 0))
            self.expected["all"].append((request, 1))
        else:
            self.expected["datapath"].extend(
                [(request, 1), (request + PULSE * FREE_PS, 0)]
            )
        await _after(drain + 4 * FREE_PS)
        assert not self.core.i_nic_rx_signal_ok.value
        await _after(request)
        assert self.pins["all" if both else "datapath"].value
        w = self.wiz
        w.rxresetdone_out.value = w.gtwiz_reset_rx_done_out.value = 0
        if both:
            w.gtwiz_reset_tx_done_out.value = w.qpll0lock_out.value = 0
            await self.traffic(enabled=False, mode=0)
            assert not w.gtwiz_userclk_tx_reset_in.value
            assert not w.gtwiz_userclk_rx_reset_in.value
            await FallingEdge(self.free)
            self.core.o_nic_phy_ctrl.value = 0
            release = int(get_sim_time("ps")) + FREE_PS * 5 // 2
            self.expected["all"].append((release, 0))
            await _after(release)
            w.qpll0lock_out.value = w.gtwiz_reset_tx_done_out.value = 1
        else:
            await _after(request + PULSE * FREE_PS)
        await ClockCycles(self.free, 6)
        assert self.edges == self.expected
        assert int(self.core.i_nic_phy_status.value) == 0b01000


@cocotb.test(timeout_time=10, timeout_unit="ms")
async def raw_loopback_and_relock(dut: Any) -> None:
    """Check both loopbacks, held reset, the first block and loss with RX stopped."""
    link = Link(dut)
    await link.start()
    await link.relock(both=True, marker=0x80123456789ABCDE)
    await link.traffic(enabled=True, mode=0)
    await link.reset(both=False)
    await link.relock(both=False, marker=0xCAFE01234567ABCD)
    await link.traffic(enabled=True, mode=2)
    await link.reset(both=True)
    await link.relock(both=True, marker=0xBEEF76543210FEDC)
    await link.traffic(enabled=True, mode=0)
    await link.loss_while_stopped()
    await link.traffic(enabled=True, mode=0)
    assert link.edges == link.expected
    dut._log.info("GTY pin transitions (ps, value) %s", link.edges)
    # Corrupt one bit between the two registers. Require the expected
    # mismatch after capture, so an earlier hold check cannot satisfy it.
    wire: deque[int] = deque()
    await link.transmit([1], wire)
    wire[63] ^= 1
    with pytest.raises(
        AssertionError, match="GTY word 8000000000000001 != 0000000000000001"
    ):
        await link.receive(wire, 1, True)
