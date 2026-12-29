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

"""Test the whole MAC/PCS in both directions against software raw-bitstream peers."""

from collections import deque
import random
from typing import Any
import zlib

import cocotb
from cocotb.triggers import Timer

from net10g.test_codec import decode_reference, encode_reference
from net10g.test_scrambler import SerialReference


def frame_words(
    payload: bytes, lane: int = 0, bad_crc: bool = False
) -> list[tuple[int, int]]:
    """Return one frame's XGMII words: /S/, preamble, body, zlib FCS, /T/, idles.

    /S/ is on ``lane`` (0 or 4), the body is padded to 60 bytes, ``bad_crc``
    flips one FCS bit, and at least 16 idles follow /T/.
    """
    body = payload.ljust(60, b"\0")
    crc = zlib.crc32(body) ^ int(bad_crc)
    symbols = [(7, 1)] * lane + [(0xFB, 1)]
    symbols += [
        (value, 0) for value in b"\x55" * 6 + b"\xd5" + body + crc.to_bytes(4, "little")
    ]
    symbols += [(0xFD, 1)]
    symbols += [(7, 1)] * ((-len(symbols)) % 8 + 16)
    return [
        (
            sum(
                value << (8 * lane)
                for lane, (value, _) in enumerate(symbols[pos : pos + 8])
            ),
            sum(
                control << lane
                for lane, (_, control) in enumerate(symbols[pos : pos + 8])
            ),
        )
        for pos in range(0, len(symbols), 8)
    ]


def raw_stream(words: list[tuple[int, int]], offset: int = 0) -> deque[int]:
    """Encode and scramble words, then pack the 66-bit blocks into 64-bit raw words.

    The first block starts ``offset`` bits in, after that many one bits.
    """
    scrambler = SerialReference()
    reservoir, count = (1 << offset) - 1, offset
    result: deque[int] = deque()
    for data, ctrl in words:
        payload, header, error = encode_reference(
            list(data.to_bytes(8, "little")), ctrl
        )
        assert not error
        block = (scrambler.word(payload) << 2) | header
        reservoir |= block << count
        count += 66
        while count >= 64:
            result.append(reservoir & ((1 << 64) - 1))
            reservoir >>= 64
            count -= 64
    return result


class WireReceiver:
    """Software receiver for the DUT's raw transmit stream; checks each frame."""

    def __init__(self) -> None:
        """Start at the reset stream's first sync-header bit."""
        self.reservoir = 0
        self.count = 0
        self.descrambler = SerialReference(True)
        self.active: bytearray | None = None
        self.frames: list[bytes] = []
        self.faults = 0
        self.interruptions = 0
        self.post_error_expected: tuple[int, int] | None = None
        self.expect_word: tuple[int, int] | None = None
        self.post_error_blocks = 0

    def word(self, value: int) -> None:
        """Consume one raw word and check every frame it completes."""
        self.reservoir |= value << self.count
        self.count += 64
        while self.count >= 66:
            header = self.reservoir & 3
            payload = (self.reservoir >> 2) & ((1 << 64) - 1)
            self.reservoir >>= 66
            self.count -= 66
            assert header in (1, 2)
            data, ctrl, error = decode_reference(self.descrambler.word(payload), header)
            assert not error, "DUT emitted an invalid block"
            if (data, ctrl) == (0xFEFEFEFEFEFEFEFE, 0xFF):
                assert (
                    self.active is not None and self.post_error_expected is not None
                ), "unexpected error block"
                self.interruptions += 1
                self.active = None
                self.expect_word = self.post_error_expected
                continue
            if self.expect_word is not None:
                assert (data, ctrl) == self.expect_word, (
                    f"unexpected block after error block: ({data:#x}, {ctrl:#x})"
                )
                self.post_error_blocks += 1
                if (data, ctrl) == (0x0200009C0200009C, 0x11):
                    self.faults += 1
                continue
            if (data, ctrl) == (0x0200009C0200009C, 0x11):
                assert self.active is None, "missing error block before fault"
                self.faults += 1
                continue
            for lane, byte in enumerate(data.to_bytes(8, "little")):
                if ctrl >> lane & 1:
                    if byte == 0xFB:
                        assert lane in (0, 4)
                        assert self.active is None
                        self.active = bytearray()
                    elif byte == 0xFD:
                        assert self.active is not None
                        packet = bytes(self.active)
                        assert packet[:7] == b"\x55" * 6 + b"\xd5"
                        assert len(packet) >= 71
                        body, fcs = packet[7:-4], packet[-4:]
                        assert zlib.crc32(body) == int.from_bytes(fcs, "little")
                        self.frames.append(body)
                        self.active = None
                    elif self.active is not None:
                        raise AssertionError("unexpected control character in a frame")
                elif self.active is not None:
                    self.active.append(byte)


async def initialize(dut: Any, *, park_rx: bool = False) -> None:
    """Reset both domains, or keep RX parked through three TX reset edges."""
    dut.i_tx_clk.value = 0
    dut.i_rx_clk.value = 0
    dut.i_rx_down_tx.value = 0
    dut.i_rx_progress_tx.value = 0
    dut.i_tx_rst.value = 1
    dut.i_rx_rst.value = 1
    dut.i_paused.value = 0
    dut.i_tx_pause.value = 0
    dut.s_axis_tvalid.value = 0
    dut.s_axis_tdata.value = 0
    dut.s_axis_tkeep.value = 0
    dut.s_axis_tlast.value = 0
    dut.s_axis_tuser.value = 0
    dut.i_csum_en.value = 0
    dut.i_csum_start.value = 0
    dut.i_csum_offset.value = 0
    dut.m_axis_tready.value = 1
    dut.i_rx_raw_data.value = 0
    dut.i_rx_raw_valid.value = 0
    dut.i_rx_signal_ok.value = 0
    dut.i_rx_commit_tag.value = 0
    for _ in range(3):
        dut.i_tx_clk.value = 0
        dut.i_rx_clk.value = 0
        await Timer(3, unit="ns")
        dut.i_tx_clk.value = 1
        dut.i_rx_clk.value = int(not park_rx)
        await Timer(3, unit="ns")
        assert int(dut.o_tx_word_tick.value)
        if not park_rx:
            assert int(dut.o_rx_xgmii_valid.value)
        assert not int(dut.o_tx_link_ready.value)
        assert not int(dut.s_axis_tready.value)
        assert not int(dut.o_tx_raw_valid.value)
        if not park_rx:
            assert not int(dut.m_axis_tvalid.value)
    dut.i_tx_clk.value = 0
    dut.i_rx_clk.value = 0
    if not park_rx:
        dut.i_tx_rst.value = 0
        dut.i_rx_rst.value = 0
        dut.i_rx_signal_ok.value = 1


async def exchange(
    dut: Any,
    incoming: deque[int],
    tx_frames: list[bytes],
    rx_expected: list[bytes],
    rng: random.Random,
    stalls: bool = True,
    signal_loss: range = range(0),
) -> None:
    """Run both directions at once and check each end.

    ``tx_frames`` go in over AXIS and must appear on the raw transmit stream.
    ``incoming`` raw words go in, and the AXIS output must match
    ``rx_expected`` and hold steady while stalled. The PMA signal is down on
    the cycles in ``signal_loss``.
    """
    tx_beats: deque[tuple[int, int, int]] = deque()
    for frame in tx_frames:
        for pos in range(0, len(frame), 8):
            beat = frame[pos : pos + 8]
            tx_beats.append(
                (
                    int.from_bytes(beat, "little"),
                    (1 << len(beat)) - 1,
                    int(pos + 8 >= len(frame)),
                )
            )
    offered: tuple[int, int, int] | None = None
    received: list[bytes] = []
    packet = bytearray()
    wire = WireReceiver()
    previous: tuple[int, int, int, int] | None = None
    raw_started = False
    dropped = relocked = False
    good_headers = 0
    drain = 0
    for cycle in range(len(incoming) + 5000):
        dut.i_tx_clk.value = 0
        dut.i_rx_clk.value = 0
        dut.i_rx_signal_ok.value = int(cycle not in signal_loss)
        if incoming:
            dut.i_rx_raw_data.value = incoming.popleft()
            dut.i_rx_raw_valid.value = 1
        else:
            dut.i_rx_raw_valid.value = 0
        ready = drain > 0 or not stalls or rng.random() < 0.85
        dut.m_axis_tready.value = int(ready)
        if offered is None and tx_beats and (not stalls or rng.random() < 0.8):
            offered = tx_beats[0]
        dut.s_axis_tvalid.value = int(offered is not None)
        if offered:
            dut.s_axis_tdata.value, dut.s_axis_tkeep.value, dut.s_axis_tlast.value = (
                offered
            )
        await Timer(3, unit="ns")
        if signal_loss:
            if cycle == signal_loss.start:
                assert int(dut.o_rx_locked.value), "no lock before signal loss"
            if cycle >= signal_loss.stop and int(dut.rx_block_valid.value):
                if int(dut.rx_block.value) & 3 in (1, 2):
                    good_headers += 1
                else:
                    good_headers = 0
        assert not int(dut.s_axis_tready.value) or int(dut.o_tx_link_ready.value)
        if int(dut.o_tx_raw_valid.value):
            raw_started = True
            wire.word(int(dut.o_tx_raw_data.value))
        elif raw_started:
            raise AssertionError("transmit raw stream paused after startup")
        if offered and int(dut.s_axis_tready.value):
            tx_beats.popleft()
            offered = None
        valid = int(dut.m_axis_tvalid.value)
        if valid and signal_loss:
            assert relocked and int(dut.o_rx_locked.value), (
                "frame offered before relock"
            )
        if drain:
            assert not valid and wire.active is None, "extra frame during drain"
        values = (
            int(dut.m_axis_tdata.value),
            int(dut.m_axis_tkeep.value),
            int(dut.m_axis_tlast.value),
            int(dut.m_axis_tuser.value),
        )
        if previous is not None:
            assert valid and values == previous, "AXIS output changed while stalled"
        previous = values if valid and not ready else None
        if valid and ready:
            data, keep, last, bad = values
            assert not bad
            assert keep != 0 and (keep & (keep + 1)) == 0
            if not last:
                assert keep == 255
            packet += data.to_bytes(8, "little")[: keep.bit_count()]
            if last:
                received.append(bytes(packet))
                packet.clear()
        assert not int(dut.o_rx_overflow.value)
        assert not int(dut.o_tx_drop.value)
        assert not int(dut.o_tx_bad_block.value)
        dut.i_tx_clk.value = 1
        # Deliberately different clock phase: no shared edge assumptions.
        await Timer(1, unit="ns")
        dut.i_rx_clk.value = 1
        await Timer(2, unit="ns")
        if cycle in signal_loss:
            dropped |= not int(dut.o_rx_locked.value)
        elif signal_loss and cycle >= signal_loss.stop and int(dut.o_rx_locked.value):
            assert dropped, "lock never dropped during signal loss"
            if not relocked:
                assert good_headers >= 64, (
                    f"relocked after only {good_headers} good headers"
                )
                relocked = True
        if drain:
            drain -= 1
            if not drain:
                break
        elif (
            not incoming
            and not tx_beats
            and len(wire.frames) == len(tx_frames)
            and len(received) == len(rx_expected)
        ):
            assert not packet and wire.active is None and previous is None, (
                "unfinished frame"
            )
            drain = 64
    else:
        raise AssertionError(
            "exchange did not finish and drain within the cycle budget"
        )
    assert not incoming and not tx_beats and offered is None
    assert not packet and wire.active is None and previous is None
    if signal_loss:
        assert dropped and relocked
    assert received == rx_expected, (
        [len(frame) for frame in received],
        [len(frame) for frame in rx_expected],
    )
    assert wire.frames == [frame.ljust(60, b"\0") for frame in tx_frames], (
        [len(frame) for frame in wire.frames],
        [len(frame) for frame in tx_frames],
    )
    assert int(dut.o_rx_locked.value)


async def _cold_start(dut: Any, local: int, rx_edge: bool) -> None:
    # Deposit the uninitialized source pair once. The next RX edge owns both flops.
    dut.u_recovery.rx_remote_fault_q.value = 0
    dut.u_recovery.rx_local_fault_q.value = local
    await initialize(dut, park_rx=True)
    assert not int(dut.i_rx_clk.value) and not int(dut.i_rx_signal_ok.value)
    assert int(dut.i_rx_rst.value)
    assert (
        int(dut.u_recovery.rx_remote_fault_q.value),
        int(dut.u_recovery.rx_local_fault_q.value),
    ) == (
        0,
        local,
    )
    if rx_edge:
        dut.i_rx_clk.value = 1
        await Timer(3, unit="ns")
        dut.i_rx_clk.value = 0
        assert int(dut.u_recovery.rx_local_fault_q.value) == 1
    await _check_parked(dut, local, rx_edge)


async def _check_parked(dut: Any, local: int, rx_edge: bool) -> None:
    """Check fault signaling and ingress with the receive clock stopped."""
    dut.i_tx_rst.value = 0

    frame = bytes(range(64))
    dut.s_axis_tdata.value = int.from_bytes(frame[:8], "little")
    dut.s_axis_tkeep.value = 0xFF
    dut.s_axis_tvalid.value = 1
    enabled = 0
    ready, transfers = [], []
    for cycle in range(1, 33):
        await Timer(3, unit="ns")
        enabled += int(dut.o_tx_word_tick.value)
        assert int(dut.rs_tx_ctrl.value) == 0x11
        assert int(dut.rs_tx_data.value) == 0x0200009C0200009C
        if int(dut.o_tx_link_ready.value):
            ready.append(cycle)
        if int(dut.s_axis_tvalid.value) and int(dut.s_axis_tready.value):
            transfers.append(cycle)
        dut.i_tx_clk.value = 1
        await Timer(3, unit="ns")
        dut.i_tx_clk.value = 0
        if transfers:
            dut.s_axis_tvalid.value = 0
        if enabled == 16:
            break
    assert enabled == 16
    dut._log.info(
        "initial=0%d RX edges=%d enabled=%d ready=%s transfers=%s",
        local,
        rx_edge,
        enabled,
        ready,
        transfers,
    )
    assert not ready and not transfers


@cocotb.test()
async def tx_release_before_first_rx_edge(dut: Any) -> None:
    """Keep ingress closed while RX is parked with signal low."""
    await _cold_start(dut, local=0, rx_edge=False)


@cocotb.test()
async def tx_restart_with_parked_rx(dut: Any) -> None:
    """Keep TX in fault when RX stops after a healthy link and TX resets."""
    await initialize(dut)
    incoming = raw_stream([(0x0707070707070707, 255)] * 512)
    await exchange(dut, incoming, [], [], random.Random(1))
    assert int(dut.o_tx_link_ready.value)
    await initialize(dut, park_rx=True)
    assert not int(dut.u_recovery.rx_local_fault_q.value) and not int(
        dut.u_recovery.rx_remote_fault_q.value
    )
    await _check_parked(dut, local=0, rx_edge=False)


@cocotb.test()
@cocotb.parametrize(rx_edge=[False, True])
async def tx_startup_local_fault(dut: Any, rx_edge: bool) -> None:
    """Check that an initial fault or one RX edge with no signal blocks TX."""
    await _cold_start(dut, local=int(not rx_edge), rx_edge=rx_edge)


@cocotb.test()
async def tx_startup_after_lock(dut: Any) -> None:
    """Require a healthy enabled idle before accepting exactly one frame."""
    await initialize(dut)
    frame = bytes(range(64))
    wire = WireReceiver()
    accepted = 0
    idle = False
    for word in raw_stream([(0x0707070707070707, 255)] * 512):
        dut.i_rx_raw_valid.value = 1
        dut.i_rx_raw_data.value = word
        dut.s_axis_tvalid.value = int(accepted < len(frame))
        dut.s_axis_tdata.value = int.from_bytes(
            frame[accepted : accepted + 8], "little"
        )
        dut.s_axis_tkeep.value = 0xFF
        dut.s_axis_tlast.value = int(accepted == 56)
        await Timer(3, unit="ns")
        if int(dut.o_tx_link_ready.value):
            assert idle and int(dut.o_rx_locked.value)
        if int(dut.s_axis_tvalid.value) and int(dut.s_axis_tready.value):
            assert int(dut.o_tx_link_ready.value)
            accepted += 8
        if int(dut.o_tx_raw_valid.value):
            wire.word(int(dut.o_tx_raw_data.value))
        if (
            int(dut.o_rx_locked.value)
            and int(dut.o_tx_word_tick.value)
            and not int(dut.tx_local_fault.value)
            and not int(dut.tx_remote_fault.value)
            and int(dut.mac_tx_ctrl.value) == 255
            and int(dut.mac_tx_data.value) == 0x0707070707070707
        ):
            idle = True
        dut.i_tx_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_rx_clk.value = 1
        await Timer(2, unit="ns")
        dut.i_tx_clk.value = 0
        dut.i_rx_clk.value = 0
    assert idle and accepted == 64 and wire.frames == [frame] and wire.active is None


@cocotb.test()
async def independent_full_duplex_peers(dut: Any) -> None:
    """Check mixed frame sizes both ways, CRC rejection, /T/ lookahead, and stalls."""
    rng = random.Random(0x10_64_66)
    await initialize(dut)
    idle = (0x0707070707070707, 255)
    words = [idle] * 700
    rx_frames = [
        rng.randbytes(length) for length in [9216, *range(60, 76), 1500, 9018, 60, 64]
    ]
    for index, frame in enumerate(rx_frames):
        words += frame_words(frame, 4 * (index % 2))
        if index == 3:
            words += frame_words(rng.randbytes(137), bad_crc=True)
            # A /T/ followed by an illegal next block fails the frame even with a
            # correct FCS: the PCS lookahead must keep the MAC from publishing it.
            for following in [
                (rng.getrandbits(64), 0),
                (0x07070707070707FD, 255),
                (0xFEFEFEFEFEFEFEFE, 255),
            ]:
                malformed = frame_words(rng.randbytes(89))
                terminate = next(
                    pos
                    for pos, (data, ctrl) in enumerate(malformed)
                    if any(
                        ctrl >> lane & 1 and data >> (8 * lane) & 255 == 0xFD
                        for lane in range(8)
                    )
                )
                malformed[terminate + 1] = following
                words += malformed + [idle] * 4
    words += [idle] * 5000
    tx_frames = [
        rng.randbytes(length)
        for length in [1, 59, *range(60, 76), 1518, 9216, 60, 1024]
    ]
    await exchange(dut, raw_stream(words, 37), tx_frames, rx_frames, rng)


@cocotb.test()
async def every_receive_bit_phase(dut: Any) -> None:
    """Lock to the raw stream at each of the 66 bit offsets and receive a frame."""
    rng = random.Random(66)
    idle = (0x0707070707070707, 255)
    for offset in range(66):
        await initialize(dut)
        frame = rng.randbytes(60 + offset)
        words = [idle] * 700 + frame_words(frame, 4 * (offset % 2)) + [idle] * 150
        await exchange(dut, raw_stream(words, offset), [], [frame], rng, stalls=False)


@cocotb.test()
async def signal_loss_discards_partial_frame_and_relocks(dut: Any) -> None:
    """Drop the frame in progress on PMA signal loss, then relock for the next one."""
    rng = random.Random(0x1055)
    await initialize(dut)
    idle = (0x0707070707070707, 255)
    damaged = rng.randbytes(9216)
    recovered = rng.randbytes(1500)
    words = [idle] * 700 + frame_words(damaged, 4) + [idle] * 700
    words += frame_words(recovered) + [idle] * 300
    await exchange(
        dut, raw_stream(words, 11), [], [recovered], rng, signal_loss=range(800, 820)
    )


@cocotb.test()
async def silent_stop(dut: Any) -> None:
    """Stop a healthy RX mid-frame, inject one edge, then recover on real replies."""
    await initialize(dut)
    incoming = raw_stream([(0x0707070707070707, 255)] * 2048)
    wire = WireReceiver()
    recovery = dut.u_recovery

    async def advance(rx: bool) -> None:
        if rx:
            dut.i_rx_raw_data.value = incoming.popleft()
            dut.i_rx_raw_valid.value = 1
        await Timer(3, unit="ns")
        if int(dut.o_tx_raw_valid.value):
            wire.word(int(dut.o_tx_raw_data.value))
        dut.i_tx_clk.value = 1
        await Timer(1, unit="ns")
        if rx:
            dut.i_rx_clk.value = 1
        await Timer(2, unit="ns")
        dut.i_tx_clk.value = 0
        dut.i_rx_clk.value = 0

    def blocked() -> None:
        assert not dut.o_tx_link_ready.value and not dut.s_axis_tready.value
        assert int(dut.rs_tx_ctrl.value) == 0x11
        assert int(dut.rs_tx_data.value) == 0x0200009C0200009C

    for _ in range(400):
        await advance(True)
    assert dut.o_tx_link_ready.value and dut.o_rx_locked.value
    dut.s_axis_tdata.value = 0x0807060504030201
    dut.s_axis_tkeep.value = 255
    dut.s_axis_tvalid.value = 1
    # The MAC is store-and-forward. A 1536-byte frame spans the timeout.
    for beat in range(192):
        dut.s_axis_tlast.value = int(beat == 191)
        if not dut.s_axis_tready.value:
            await advance(True)
        assert dut.s_axis_tready.value
        await advance(True)
    dut.s_axis_tlast.value = 0
    # Keep the AXIS transfer held through a fault. The interrupted packet
    # can finish inside the MAC but its tail must never reach the wire.
    started = False
    for _ in range(40):
        await advance(True)
        if wire.active is not None:
            started = True
            break
    assert started
    before = wire.faults
    wire.post_error_expected = (0x0200009C0200009C, 0x11)
    for edge in range(1, 297):
        await advance(edge == 180)
        assert dut.o_rx_locked.value and dut.i_rx_signal_ok.value
        if edge >= 135:
            blocked()
            assert not recovery.tx_request_q.value
    assert wire.interruptions == 1
    assert wire.faults >= before + 120 and wire.active is None
    assert wire.post_error_blocks == wire.faults - before
    wire.post_error_expected = None
    wire.expect_word = None
    # Interrupt another startup after a high is in flight. A stale reply
    # from it must not reopen the next generation.
    for _ in range(130):
        await advance(True)
        if recovery.tx_request_q.value:
            break
    assert recovery.tx_request_q.value and not recovery.tx_reply.value
    dut.i_tx_rst.value = 1
    await advance(False)
    wire = WireReceiver()
    dut.i_tx_rst.value = 0
    dut.s_axis_tvalid.value = 0
    for _ in range(150):
        await advance(False)
        blocked()
    low = high = idle = False
    for _ in range(440):
        if not recovery.tx_reply.value and not recovery.tx_request_q.value:
            low = True
        if recovery.tx_request_q.value and recovery.tx_reply.value:
            assert low
            high = True
        if dut.o_tx_link_ready.value:
            assert high and idle
            break
        if high and dut.o_tx_word_tick.value and not dut.tx_local_fault.value:
            idle |= (int(dut.mac_tx_ctrl.value), int(dut.mac_tx_data.value)) == (
                255,
                0x0707070707070707,
            )
        await advance(True)
    assert low and high and idle and dut.o_tx_link_ready.value


@cocotb.test()
async def remote_fault_interrupts_frame_with_error_block(dut: Any) -> None:
    """Mid-frame remote fault replaces the tail with one error block, then idles."""
    await initialize(dut)
    scrambler = SerialReference()
    reservoir = count = 0
    wire = WireReceiver()

    def next_raw(word: tuple[int, int]) -> int:
        nonlocal reservoir, count
        while count < 64:
            payload, header, error = encode_reference(
                list(word[0].to_bytes(8, "little")), word[1]
            )
            assert not error
            reservoir |= ((scrambler.word(payload) << 2) | header) << count
            count += 66
        raw = reservoir & ((1 << 64) - 1)
        reservoir >>= 64
        count -= 64
        return raw

    idle_word = (0x0707070707070707, 0xFF)
    remote_fault = (0x0200009C0200009C, 0x11)

    async def advance(word: tuple[int, int]) -> None:
        dut.i_rx_raw_data.value = next_raw(word)
        dut.i_rx_raw_valid.value = 1
        await Timer(3, unit="ns")
        assert not dut.o_tx_bad_block.value
        if int(dut.o_tx_raw_valid.value):
            wire.word(int(dut.o_tx_raw_data.value))
        dut.i_tx_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_rx_clk.value = 1
        await Timer(2, unit="ns")
        dut.i_tx_clk.value = 0
        dut.i_rx_clk.value = 0

    for _ in range(400):
        await advance(idle_word)
    assert dut.o_tx_link_ready.value and dut.o_rx_locked.value
    dut.s_axis_tdata.value = 0x0807060504030201
    dut.s_axis_tkeep.value = 255
    dut.s_axis_tvalid.value = 1
    for beat in range(192):
        dut.s_axis_tlast.value = int(beat == 191)
        if not dut.s_axis_tready.value:
            await advance(idle_word)
        assert dut.s_axis_tready.value
        await advance(idle_word)
    dut.s_axis_tlast.value = 0
    dut.s_axis_tvalid.value = 0
    started = False
    for _ in range(40):
        await advance(idle_word)
        if wire.active is not None:
            started = True
            break
    assert started
    before = wire.faults
    wire.post_error_expected = idle_word
    for _ in range(128):
        await advance(remote_fault)
    assert not dut.o_tx_link_ready.value and dut.o_rx_remote_fault.value
    assert not dut.o_rx_local_fault.value
    assert wire.interruptions == 1 and wire.faults == before and wire.active is None
    assert wire.post_error_blocks >= 64


@cocotb.test(timeout_time=250, timeout_unit="us")
async def remote_fault_at_start_and_transient_recovery(dut: Any) -> None:
    """Fault right after /S/ emits one /E/; transient RF/LF recovers without TX reset."""
    await initialize(dut)
    scrambler = SerialReference()
    reservoir = count = 0
    wire = WireReceiver()
    rx_received: list[bytes] = []
    rx_buf = bytearray()
    rx_queue: deque[tuple[int, int]] = deque()

    def next_raw(word: tuple[int, int]) -> int:
        nonlocal reservoir, count
        while count < 64:
            source = rx_queue.popleft() if rx_queue else word
            payload, header, error = encode_reference(
                list(source[0].to_bytes(8, "little")), source[1]
            )
            assert not error
            reservoir |= ((scrambler.word(payload) << 2) | header) << count
            count += 66
        raw = reservoir & ((1 << 64) - 1)
        reservoir >>= 64
        count -= 64
        return raw

    idle_word = (0x0707070707070707, 0xFF)
    local_fault = (0x0100009C0100009C, 0x11)
    remote_fault = (0x0200009C0200009C, 0x11)

    stalled_beat: tuple[int, int, int] | None = None

    async def advance(word: tuple[int, int]) -> None:
        nonlocal stalled_beat
        dut.i_rx_raw_data.value = next_raw(word)
        dut.i_rx_raw_valid.value = 1
        dut.m_axis_tready.value = 1
        await Timer(3, unit="ns")
        # Sample the source on every TX edge, including link recovery.
        beat = None
        if int(dut.s_axis_tvalid.value):
            beat = (
                int(dut.s_axis_tdata.value),
                int(dut.s_axis_tkeep.value),
                int(dut.s_axis_tlast.value),
            )
        if stalled_beat is not None:
            assert beat == stalled_beat, "TX source changed a stalled beat"
        stalled_beat = None if int(dut.s_axis_tready.value) else beat
        assert not dut.o_tx_bad_block.value
        if int(dut.o_tx_raw_valid.value):
            wire.word(int(dut.o_tx_raw_data.value))
        if int(dut.m_axis_tvalid.value):
            nbytes = int(dut.m_axis_tkeep.value).bit_count()
            rx_buf.extend(int(dut.m_axis_tdata.value).to_bytes(8, "little")[:nbytes])
            if int(dut.m_axis_tlast.value):
                rx_received.append(bytes(rx_buf))
                rx_buf.clear()
        dut.i_tx_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_rx_clk.value = 1
        await Timer(2, unit="ns")
        dut.i_tx_clk.value = 0
        dut.i_rx_clk.value = 0

    for _ in range(400):
        await advance(idle_word)
    assert dut.o_tx_link_ready.value and dut.o_rx_locked.value

    def drive_sweep_beat(beat: int) -> int:
        """Hold the pending beat through link backpressure, including fault recovery."""
        dut.s_axis_tvalid.value = int(beat < 16)
        dut.s_axis_tlast.value = int(beat == 15)
        return beat + int(beat < 16 and int(dut.s_axis_tready.value))

    # Part A: start TX at step 0 and sweep RF onset delay to hit the exact
    # word tick where /S/ (rs_tx_ctrl == 0x01, lane 0 == 0xFB) is followed
    # immediately by !o_tx_link_ready with zero 8'h00 data words entering
    # tx_in_frame_q.
    hit_start_adjacent = False
    for rf_delay in range(44):
        dut.s_axis_tdata.value = 0x0807060504030201
        dut.s_axis_tkeep.value = 255
        dut.s_axis_tvalid.value = 0
        dut.s_axis_tlast.value = 0
        sent_beats = 0
        saw_start = False
        data_words = 0
        interrupted_at_start = False
        before_intr = wire.interruptions
        for step in range(rf_delay + 48):
            sent_beats = drive_sweep_beat(sent_beats)
            if step == rf_delay:
                wire.post_error_expected = idle_word
            if int(dut.o_tx_word_tick.value):
                ctrl = int(dut.rs_tx_ctrl.value)
                data = int(dut.rs_tx_data.value)
                if not int(dut.o_tx_link_ready.value):
                    if saw_start and data_words == 0 and not interrupted_at_start:
                        interrupted_at_start = True
                elif ctrl == 0x01 and (data & 0xFF) == 0xFB:
                    saw_start = True
                elif ctrl == 0x00 and saw_start:
                    data_words += 1
            await advance(remote_fault if step >= rf_delay else idle_word)
        assert int(dut.o_rx_remote_fault.value) and not int(dut.o_tx_link_ready.value)
        assert wire.active is None
        if interrupted_at_start:
            assert wire.interruptions == before_intr + 1, (
                "fault right after /S/ did not emit an error block"
            )
            hit_start_adjacent = True
        # Clear RF without resetting TX, and confirm link recovers cleanly.
        wire.post_error_expected = None
        wire.expect_word = None
        for _ in range(300):
            sent_beats = drive_sweep_beat(sent_beats)
            await advance(idle_word)
        assert sent_beats == 16 and wire.active is None
        assert int(dut.o_tx_link_ready.value)
        assert not int(dut.o_rx_remote_fault.value)
        assert not int(dut.o_rx_local_fault.value)
        if hit_start_adjacent:
            break
    assert hit_start_adjacent, "sweep never aligned fault immediately after /S/"
    wire.frames.clear()
    intr_before_b = wire.interruptions

    # Part B: transient RF -> LF -> clear mid-jumbo TX frame without i_tx_rst.
    dut.s_axis_tdata.value = 0x1817161514131211
    dut.s_axis_tkeep.value = 255
    dut.s_axis_tvalid.value = 1
    dut.s_axis_tlast.value = 0
    for beat in range(1125):
        dut.s_axis_tlast.value = int(beat == 1124)  # 9000 bytes
        while not int(dut.s_axis_tready.value):
            await advance(idle_word)
        await advance(idle_word)
    dut.s_axis_tvalid.value = 0
    dut.s_axis_tlast.value = 0
    started = False
    for _ in range(120):
        await advance(idle_word)
        active = wire.active
        if active is not None and len(active) >= 64:
            started = True
            break
    assert started, "jumbo frame did not reach 64 wire bytes"
    wire.post_error_expected = idle_word
    for _ in range(40):
        await advance(remote_fault)
    assert int(dut.o_rx_remote_fault.value) and not int(dut.o_tx_link_ready.value)
    assert wire.interruptions == intr_before_b + 1 and wire.active is None

    # Switch from RF to LF while still suppressing the jumbo tail.
    wire.post_error_expected = None
    wire.expect_word = None
    faults_before_lf = wire.faults
    for _ in range(40):
        await advance(local_fault)
    assert int(dut.o_rx_local_fault.value) and not int(dut.o_tx_link_ready.value)
    assert wire.faults > faults_before_lf and wire.active is None

    # Clear all faults with quiet idles without i_tx_rst while MAC TX drains.
    for _ in range(1600):
        await advance(idle_word)
        if int(dut.o_tx_link_ready.value):
            break
    assert int(dut.o_tx_link_ready.value)
    assert not int(dut.o_rx_remote_fault.value) and not int(dut.o_rx_local_fault.value)
    assert (
        wire.interruptions == intr_before_b + 1
        and wire.active is None
        and not wire.frames
    )

    # Post-recovery TX and RX frames both complete intact without i_tx_rst.
    tx_body = bytes((i * 13 + 7) & 0xFF for i in range(256))
    rx_body = bytes((i * 29 + 3) & 0xFF for i in range(256))
    rx_queue.extend(frame_words(rx_body))
    tx_off = 0
    for _ in range(400):
        if tx_off < len(tx_body):
            chunk = tx_body[tx_off : tx_off + 8]
            dut.s_axis_tdata.value = int.from_bytes(chunk, "little")
            dut.s_axis_tkeep.value = (1 << len(chunk)) - 1
            dut.s_axis_tvalid.value = 1
            dut.s_axis_tlast.value = int(tx_off + 8 >= len(tx_body))
            if int(dut.s_axis_tready.value):
                tx_off += 8
        else:
            dut.s_axis_tvalid.value = 0
            dut.s_axis_tlast.value = 0
        await advance(idle_word)
        if wire.frames and rx_received:
            break
    assert wire.frames == [tx_body] and rx_received == [rx_body]
