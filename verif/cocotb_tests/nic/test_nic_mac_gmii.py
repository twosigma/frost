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

"""Exercise nic_mac_1g across its core AXI4-Stream and GMII wire boundaries."""

from collections import deque
import zlib
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import LogicObject
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge, Timer, with_timeout
from cocotb.utils import get_sim_time


def _wire_frame(payload: bytes) -> bytes:
    padded = payload.ljust(60, b"\0")
    return b"\x55" * 7 + b"\xd5" + padded + zlib.crc32(padded).to_bytes(4, "little")


class GmiiPeer:
    """Drive independent receive symbols and collect the transmitted wire bytes."""

    def __init__(self, dut: Any) -> None:
        """Bind the MAC boundary and initialize the packet queues."""
        self.dut = dut
        self.period = 1
        self.rx_beats = 0
        # The PCS status_vector, driven on i_pcs_status (a level in i_rx_clk).
        self.status = 0
        self.symbols: deque[int] = deque()
        self.tx_starts = 0
        self.transmitted: deque[bytes] = deque()
        self.received: deque[bytes] = deque()

    async def wire(self) -> None:
        """Sample the registered TX outputs at the PHY's active clock edge."""
        cycle = 0
        frame = bytearray()
        while True:
            await FallingEdge(self.dut.i_rx_clk)
            enabled = cycle % self.period == 0
            symbol = self.symbols.popleft() if enabled and self.symbols else 0
            if enabled:
                self.dut.i_rx_signal_ok.value = int(not (symbol & 0x400))
            self.dut.i_gmii_rx_clk_en.value = int(enabled)
            self.dut.i_gmii_rxd.value = symbol & 0xFF
            self.dut.i_gmii_rx_dv.value = (symbol >> 8) & 1
            self.dut.i_gmii_rx_er.value = (symbol >> 9) & 1
            self.dut.i_pcs_status.value = self.status
            await RisingEdge(self.dut.i_rx_clk)
            if enabled:
                assert not int(self.dut.o_gmii_tx_er.value), (
                    "unexpected GMII transmit error"
                )
                if int(self.dut.o_gmii_tx_en.value):
                    if not frame:
                        self.tx_starts += 1
                    frame.append(int(self.dut.o_gmii_txd.value))
                elif frame:
                    self.transmitted.append(bytes(frame))
                    frame.clear()
            cycle += 1

    async def collect(self) -> None:
        """Accept core-side AXI4-Stream RX beats with periodic backpressure."""
        cycle = 0
        frame = bytearray()
        while True:
            await FallingEdge(self.dut.i_clk)
            ready = cycle % 7 != 0
            self.dut.m_axis_rx_tready.value = int(ready)
            await RisingEdge(self.dut.i_clk)
            if ready and int(self.dut.m_axis_rx_tvalid.value):
                self.rx_beats += 1
                nbytes = int(self.dut.m_axis_rx_tkeep.value).bit_count()
                data = int(self.dut.m_axis_rx_tdata.value).to_bytes(8, "little")
                frame.extend(data[:nbytes])
                if int(self.dut.m_axis_rx_tlast.value):
                    self.received.append(bytes(frame))
                    frame.clear()
            cycle += 1

    def inject(
        self,
        frame: bytes,
        error_byte: int = -1,
        extra_errors: tuple[int, ...] = (),
    ) -> None:
        """Queue a GMII frame followed by the minimum Ethernet interpacket gap."""
        errors = {error_byte, *extra_errors}
        self.symbols.extend(
            byte | 0x100 | (0x200 if index in errors else 0)
            for index, byte in enumerate(frame)
        )
        self.symbols.extend([0] * 12)


async def _send(dut: Any, payload: bytes) -> None:
    for offset in range(0, len(payload), 8):
        word = payload[offset : offset + 8]
        while True:
            await FallingEdge(dut.i_clk)
            dut.s_axis_tx_tvalid.value = 1
            dut.s_axis_tx_tdata.value = int.from_bytes(word, "little")
            dut.s_axis_tx_tkeep.value = (1 << len(word)) - 1
            dut.s_axis_tx_tlast.value = int(offset + 8 >= len(payload))
            await Timer(1, unit="ns")
            ready = int(dut.s_axis_tx_tready.value)
            await RisingEdge(dut.i_clk)
            if ready:
                break
    await FallingEdge(dut.i_clk)
    dut.s_axis_tx_tvalid.value = 0


async def _take(queue: deque[bytes], clock: LogicObject) -> bytes:
    while not queue:
        await RisingEdge(clock)
    return queue.popleft()


async def _restart_and_wait_ready(dut: Any) -> None:
    await FallingEdge(dut.i_clk)
    dut.i_restart.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_restart.value = 0
    for _ in range(400):
        if int(dut.o_ready.value) == 3:
            return
        await ClockCycles(dut.i_clk, 1)
    raise AssertionError("MAC domains did not reach ready after restart")


async def _start_peer(dut: Any) -> GmiiPeer:
    for name, value in {
        "i_rst": 1,
        "i_soft_rst": 0,
        "i_restart": 0,
        "i_tx_clk_ok": 1,
        "i_rx_clk_ok": 1,
        "i_mac_loopback": 0,
        "s_axis_tx_tvalid": 0,
        "s_axis_tx_tdata": 0,
        "s_axis_tx_tkeep": 0,
        "s_axis_tx_tlast": 0,
        "s_axis_tx_tuser": 0,
        "i_tx_csum": 0,
        "i_station_mac": 0,
        "i_pause_ctrl": 0,
        "i_pause_high_water": 0,
        "i_pause_low_water": 0,
        "i_pause_interval": 0xFFFF,
        "i_rx_fifo_limit": int(dut.RX_FIFO_DEPTH.value),
        "i_rx_fifo_limit_wr": 0,
        "i_rx_desc_starved": 0,
        "m_axis_rx_tready": 0,
        "i_gmii_rxd": 0,
        "i_gmii_rx_dv": 0,
        "i_gmii_rx_er": 0,
        "i_gmii_rx_clk_en": 1,
        "i_pcs_status": 0,
        "i_rx_signal_ok": 1,
    }.items():
        getattr(dut, name).value = value
    for name, period in (("i_clk", 6), ("i_tx_clk", 8), ("i_rx_clk", 8)):
        Clock(getattr(dut, name), period, unit="ns").start()
    await ClockCycles(dut.i_clk, 20)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    await _restart_and_wait_ready(dut)
    peer = GmiiPeer(dut)
    cocotb.start_soon(peer.wire())
    cocotb.start_soon(peer.collect())
    await ClockCycles(dut.i_clk, 40)

    return peer


@cocotb.test()
async def gmii_frames_and_errors(dut: Any) -> None:
    """Check each termination lane, jumbo frames, rate enables and error recovery."""
    peer = await _start_peer(dut)
    cases = [(1, length) for length in (14, *range(60, 68), 1514, 9014)]
    cases.extend([(10, 61), (100, 67)])
    for period, length in cases:
        peer.period = period
        payload = bytes((index * 19 + length) & 255 for index in range(length))
        peer.inject(_wire_frame(payload))
        await with_timeout(_send(dut, payload), 10, "ms")
        transmitted = await with_timeout(_take(peer.transmitted, dut.i_clk), 10, "ms")
        received = await with_timeout(_take(peer.received, dut.i_clk), 10, "ms")
        assert transmitted == _wire_frame(payload), (period, length, transmitted[:16])
        assert received == payload.ljust(60, b"\0"), (period, length)

    peer.period = 1
    payload = bytes(range(80))
    bad_fcs = bytearray(_wire_frame(payload))
    bad_fcs[-1] ^= 1
    peer.inject(bytes(bad_fcs))
    peer.inject(_wire_frame(payload), error_byte=21)
    peer.inject(b"\x55\x54\xd5" + _wire_frame(payload)[8:])
    peer.inject(_wire_frame(payload))
    assert await with_timeout(_take(peer.received, dut.i_clk), 1, "ms") == payload
    await ClockCycles(dut.i_clk, 100)
    assert not peer.received, "an invalid frame reached the NIC"
    totals = int(dut.o_totals.value)
    assert (totals >> 128) & ((1 << 64) - 1), "bad FCS was not counted"
    assert (totals >> 64) & ((1 << 64) - 1), "GMII receive error was not counted"
    assert (totals >> (64 * 6)) & ((1 << 64) - 1) == 1
    assert (totals >> (64 * 7)) & ((1 << 64) - 1) == 1


@cocotb.test()
async def strict_pre_delimiter_matrix(dut: Any) -> None:
    """Strict receive rejects errored preamble symbols and accepts clean shortened preambles."""
    from cocotb_tests.nic.test_nic_rx_preamble_er import _check_preamble_matrix

    await _check_preamble_matrix(dut, tolerant=False)


@cocotb.test(timeout_time=1, timeout_unit="ms")
@cocotb.parametrize(period=[1, 10, 100], case=["control", "successor", "restart"])
async def gmii_signal_loss_mid_frame(dut: Any, period: int, case: str) -> None:
    """Drop signal alone after three complete data words and three more bytes."""
    peer = await _start_peer(dut)
    peer.period = period
    mac = dut.u_mac_rx
    idle = int(mac.free_words.value)
    first = bytes(range(200))
    good = b"next" + bytes(range(60))
    wire = _wire_frame(first)
    cut = 8 + 3 * 8 + 3
    if case == "control":
        peer.inject(wire)
        peer.symbols.extend([0] * 4)  # Match the 16 idle bytes after loss.
    else:
        peer.symbols.extend(0x100 | byte for byte in wire[:cut])
        # Keep DV asserted and ER clear for the 64 missing signal samples.
        peer.symbols.extend(0x500 | byte for byte in wire[cut : cut + 64])
        peer.symbols.extend([0] * 16)
    if case != "restart":
        peer.inject(_wire_frame(good))

    starts, bad = [], []
    lost = 0
    drained = 0
    while peer.symbols or drained < 64:
        await RisingEdge(dut.i_rx_clk)
        if not peer.symbols:
            drained += 1
        if int(dut.i_gmii_rx_clk_en.value) and not int(dut.i_rx_signal_ok.value):
            assert int(dut.i_gmii_rx_dv.value) and not int(dut.i_gmii_rx_er.value)
            if not lost:
                assert int(dut.gmii_rx_lane_q.value) == 3
                assert int(mac.free_words.value) == idle - 3
            lost += 1
        if (
            int(dut.xgmii_rx_en_q.value)
            and int(dut.xgmii_rx_ctrl_q.value) == 1
            and int(dut.xgmii_rx_data_q.value) & 255 == 0xFB
        ):
            starts.append(get_sim_time("ns"))
        if int(dut.rx_bad_frame.value):
            bad.append(get_sim_time("ns"))
    assert lost == (0 if case == "control" else 64)
    assert len(starts) == (1 if case == "restart" else 2)
    dut._log.info(
        "period=%d %s lost=%d /S/ ns=%s bad ns=%s", period, case, lost, starts, bad
    )
    if case == "restart":
        assert not peer.rx_beats and not int(dut.m_axis_rx_tvalid.value)
        await FallingEdge(dut.i_clk)
        dut.i_rx_clk_ok.value = 0
        await ClockCycles(dut.i_clk, 64)
        assert int(dut.o_ready.value) == 1 and int(dut.rx_rst.value)
        dut.i_rx_clk_ok.value = 1
        await ClockCycles(dut.i_clk, 128)
        assert int(dut.o_ready.value) == 3

    expected = {"control": [first, good], "successor": [good], "restart": []}[case]
    assert list(peer.received) == expected
    assert peer.rx_beats == sum(len(frame) // 8 for frame in expected)
    assert int(mac.free_words.value) == int(mac.rollback_free_words.value) == idle
    assert int(mac.descriptor_count.value) == 0
    totals = int(dut.o_totals.value)
    for index in (0, 1, 2, 6, 7):  # overflow, bad frame, FCS, preamble drop, ER
        count = (totals >> (64 * index)) & ((1 << 64) - 1)
        assert count == (len(bad) if index == 1 else 0), (index, count)
    assert len(bad) == int(case == "successor")


@cocotb.test(timeout_time=2, timeout_unit="ms")
async def gmii_tx_signal_loss_and_runt_overlength_rx(dut: Any) -> None:
    """Drop i_rx_signal_ok mid-TX to stall the next frame; drop GMII runts and overlength."""
    peer = await _start_peer(dut)
    for period in (1, 10):
        peer.period = period
        f1 = bytes((i * 11 + 5 + period) & 255 for i in range(512))
        f2 = bytes((i * 23 + 9 + period) & 255 for i in range(512))

        async def send_pair(first: bytes = f1, second: bytes = f2) -> None:
            await _send(dut, first)
            await _send(dut, second)

        starts = peer.tx_starts
        feeder = cocotb.start_soon(send_pair())
        # Wait until frame 1 is actively streaming on GMII TX, then drop rx_signal_ok.
        tx_seen = 0
        for _ in range(4000 * period):
            await RisingEdge(dut.i_rx_clk)
            if int(dut.i_gmii_rx_clk_en.value) and int(dut.o_gmii_tx_en.value):
                tx_seen += 1
                if tx_seen >= 24:
                    break
        assert tx_seen >= 24
        # Queue loss symbols and restore the signal after checking the gate.
        peer.symbols.extend([0x400] * 1200)
        got1 = await with_timeout(_take(peer.transmitted, dut.i_clk), 2, "ms")
        assert got1 == _wire_frame(f1)
        # While rx_signal_ok stays low, link TX ready must clear and frame 2 must wait.
        await ClockCycles(dut.i_clk, 40 * period)
        assert not (int(dut.o_link.value) & (1 << 4)), (
            "tx_link_ready stayed high on signal loss"
        )
        assert not int(dut.mac_tx_tready.value), (
            "mac_tx_tready stayed high on signal loss"
        )
        assert peer.tx_starts == starts + 1 and not peer.transmitted
        # Restore signal and confirm link ready returns and frame 2 completes intact.
        peer.symbols.clear()
        await with_timeout(feeder, 2, "ms")
        got2 = await with_timeout(_take(peer.transmitted, dut.i_clk), 2, "ms")
        assert got2 == _wire_frame(f2)
        assert int(dut.o_link.value) & (1 << 4)

        # Inject GMII 0B runt, 59B CRC-valid runt, and 9217B overlength frame, then 100B good.
        if period == 1:
            totals_before = int(dut.o_totals.value)
            bad_before = (totals_before >> 64) & ((1 << 64) - 1)
            fcs_before = (totals_before >> 128) & ((1 << 64) - 1)
            runt0 = b"\x55" * 7 + b"\xd5"
            body59 = bytes(range(59))
            runt59 = (
                b"\x55" * 7
                + b"\xd5"
                + body59
                + zlib.crc32(body59).to_bytes(4, "little")
            )
            body9217 = bytes((i * 7 + 1) & 255 for i in range(9217))
            over9217 = (
                b"\x55" * 7
                + b"\xd5"
                + body9217
                + zlib.crc32(body9217).to_bytes(4, "little")
            )
            good = bytes((i * 17 + 3) & 255 for i in range(100))
            for bad_wire in (runt0, runt59, over9217):
                peer.inject(bad_wire)
            peer.inject(_wire_frame(good))
            assert await with_timeout(_take(peer.received, dut.i_clk), 2, "ms") == good
            await ClockCycles(dut.i_clk, 200)
            assert not peer.received
            totals_after = int(dut.o_totals.value)
            bad_after = (totals_after >> 64) & ((1 << 64) - 1)
            fcs_after = (totals_after >> 128) & ((1 << 64) - 1)
            assert bad_after == bad_before + 3, (bad_before, bad_after)
            assert fcs_after == fcs_before, (fcs_before, fcs_after)
