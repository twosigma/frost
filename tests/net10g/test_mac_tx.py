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

"""Wire-level checks of the transmit MAC on its own.

No RX RTL is involved: the monitor checks XGMII framing itself and compares
each FCS with zlib. Each enabled clock carries one XGMII word.
"""

import os
import random
import zlib
from typing import Any

import cocotb
from cocotb.triggers import Timer

MAX_FRAME_BYTES = int(os.environ.get("NET10G_MAX_FRAME_BYTES", "9216"))
IDLE_WORD = 0x0707070707070707


def wire_frame(payload: bytes) -> bytes:
    """Return the bytes between SFD and /T/: payload padded to 60 bytes, then FCS."""
    padded = payload + bytes(max(0, 60 - len(payload)))
    return padded + zlib.crc32(padded).to_bytes(4, "little")


class TxBench:
    """Drive AXIS and check every XGMII word the MAC emits."""

    def __init__(self, dut: Any, seed: int = 0x10A0) -> None:
        """Initialize deterministic random stimulus and wire monitor state."""
        self.dut = dut
        self.rng = random.Random(seed)
        self.frames: list[bytes] = []
        self.partial: bytearray | None = None
        self.idle_bytes = 100
        self.drops = 0
        self.stalled = 0
        self.disabled = 0
        self.held_output: tuple[int, int] | None = None
        self.ticks = 0

    def observe(self, data: int, ctrl: int) -> None:
        """Validate framing and collect payload, padding and FCS bytes."""
        lanes = data.to_bytes(8, "little")
        if ctrl & 1 and lanes[0] == 0xFB:
            assert self.partial is None, "nested start"
            assert self.idle_bytes >= 12, f"IFG too short: {self.idle_bytes}"
            assert ctrl == 1
            assert lanes[1:] == b"\x55" * 6 + b"\xd5"
            self.partial = bytearray()
            return
        for lane, byte in enumerate(lanes):
            if ctrl & (1 << lane):
                if byte == 0xFD:
                    assert self.partial is not None, "termination without start"
                    self.frames.append(bytes(self.partial))
                    self.partial = None
                    self.idle_bytes = 0
                else:
                    assert byte == 0x07, f"unexpected control {byte:#x}"
                    assert self.partial is None, "wire paused inside frame"
                    self.idle_bytes += 1
            else:
                assert self.partial is not None, "data outside frame"
                self.partial.append(byte)

    async def cycle(
        self,
        beat: tuple[int, int, int, int] | None = None,
        *,
        enable: bool | None = None,
        reset: bool = False,
    ) -> bool:
        """Advance one physical clock and return whether AXIS transferred."""
        dut = self.dut
        if enable is None:
            enable = self.rng.randrange(5) != 0
        dut.i_clk.value = 0
        dut.i_rst.value = int(reset)
        dut.i_enable.value = int(enable)
        dut.s_axis_tvalid.value = int(beat is not None)
        data, keep, last, user = beat if beat is not None else (0, 0, 0, 0)
        dut.s_axis_tdata.value = data
        dut.s_axis_tkeep.value = keep
        dut.s_axis_tlast.value = last
        dut.s_axis_tuser.value = user
        await Timer(5, unit="ns")
        ready = int(dut.s_axis_tready.value)
        if not enable:
            assert not ready, "AXIS handshake advertised while disabled"
        accepted = not reset and beat is not None and bool(ready)
        self.stalled += int(beat is not None and enable and not ready and not reset)
        dut.i_clk.value = 1
        await Timer(5, unit="ns")
        output = (int(dut.o_xgmii_data.value), int(dut.o_xgmii_ctrl.value))
        drop = int(dut.o_drop.value)
        if reset:
            assert output == (IDLE_WORD, 0xFF)
            assert not drop
            assert int(dut.s_axis_tready.value) == int(enable)
            self.partial = None
            self.idle_bytes = 100
        elif enable:
            self.observe(*output)
            self.drops += drop
        else:
            self.disabled += 1
            assert output == self.held_output, "XGMII changed on disabled clock"
            assert not drop, "drop event lasted more than one physical clock"
        self.held_output = output
        self.ticks += 1
        return accepted

    async def reset(self) -> None:
        """Reset both sides of the transmitter."""
        self.dut.i_paused.value = 0
        self.dut.i_tx_pause.value = 0
        self.dut.i_csum_en.value = 0
        self.dut.i_csum_start.value = 0
        self.dut.i_csum_offset.value = 0
        for _ in range(3):
            await self.cycle(reset=True, enable=True)
        await self.cycle(enable=True)

    async def beat(
        self,
        data: int,
        keep: int = 0xFF,
        last: bool = False,
        user: bool = False,
        *,
        stall: bool = True,
    ) -> None:
        """Hold a beat stable until an enabled AXIS handshake."""
        if stall:
            for _ in range(self.rng.randrange(3)):
                await self.cycle()
        packed = (data, keep, int(last), int(user))
        for _ in range(10000):
            if await self.cycle(packed):
                return
        raise AssertionError("AXIS failed to accept a beat")

    async def packet(
        self, data: bytes, *, user_beat: int | None = None, stall: bool = True
    ) -> None:
        """Send a packet, optionally marking one beat with the abort flag."""
        for index, offset in enumerate(range(0, len(data), 8)):
            chunk = data[offset : offset + 8]
            await self.beat(
                int.from_bytes(chunk, "little"),
                (1 << len(chunk)) - 1,
                offset + len(chunk) == len(data),
                index == user_beat,
                stall=stall,
            )

    async def drain(self, frames: int) -> None:
        """Wait for expected frames and check that no extra packet follows."""
        for _ in range(4 * MAX_FRAME_BYTES + 100):
            if len(self.frames) >= frames and self.partial is None:
                break
            await self.cycle()
        else:
            raise AssertionError(f"only {len(self.frames)} of {frames} frames arrived")
        for _ in range(50):
            await self.cycle()
        assert len(self.frames) == frames
        assert self.partial is None


@cocotb.test()
async def padding_crc_stalls_and_lane_endings(dut: Any) -> None:
    """Check payloads, padding, the FCS, and clock-enable pauses."""
    bench = TxBench(dut)
    await bench.reset()
    sizes = [1, 7, 8, 9, *range(55, 81), 127, 1518, 1522, 9014, MAX_FRAME_BYTES]
    sizes = [size for size in sizes if size <= MAX_FRAME_BYTES]
    sizes += [bench.rng.randint(1, min(2048, MAX_FRAME_BYTES)) for _ in range(50)]
    expected = []
    for size in sizes:
        payload = bench.rng.randbytes(size)
        expected.append(wire_frame(payload))
        await bench.packet(payload)
    await bench.drain(len(expected))
    assert bench.frames == expected
    assert bench.drops == 0
    assert bench.disabled > 100


def csum_reference(payload: bytes, start: int, offset: int) -> bytes:
    """Return the frame with the ones-complement sum from start written at start+offset.

    The sum covers 16-bit big-endian words from `start` to the end, with a zero
    pad byte after an odd last byte, and includes the field's old value. A zero
    result is sent as 0xffff. An unusable request leaves the frame unchanged.
    """
    pos = start + offset
    if offset == 0 or start % 2 or offset % 2 or pos + 2 > len(payload):
        return payload
    total = 0
    for i in range(start, len(payload), 2):
        low = payload[i + 1] if i + 1 < len(payload) else 0
        total += (payload[i] << 8) | low
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    value = 0xFFFF if total == 0xFFFF else (~total & 0xFFFF)
    out = bytearray(payload)
    out[pos] = value >> 8
    out[pos + 1] = value & 0xFF
    return bytes(out)


@cocotb.test()
async def transmit_checksum_offload(dut: Any) -> None:
    """Check that the MAC writes the checksum into the frame and the FCS covers it.

    Frames of many lengths, with the start and the field in every lane and
    across beats, odd lengths, unusable requests that must pass unchanged, a
    sum that folds to 0xffff, and back-to-back frames with different requests.
    """
    bench = TxBench(dut, 0xC5C5)
    await bench.reset()
    expected = []
    cases = []
    sizes = [2, 3, 20, 33, 34, 40, 59, 60, 61, 64, 65, 100, 1500, 1518]
    sizes = [size for size in sizes if size <= MAX_FRAME_BYTES]
    for size in sizes:
        for _ in range(6):
            start = 2 * bench.rng.randrange(0, min(size // 2 + 1, 100))
            offset = 2 * bench.rng.randrange(0, 12)
            cases.append((size, start, offset, bench.rng.random() < 0.9))
    # The field at each lane of a word, with the start on a word boundary.
    for lane in (0, 2, 4, 6):
        cases.append((70, 16, 8 + lane, True))
    # Requests that must leave the frame alone: odd values, the field past the end.
    cases += [(40, 3, 6, True), (40, 4, 5, True), (40, 4, 40, True), (40, 4, 0, True)]
    for size, start, offset, enable in cases:
        payload = bench.rng.randbytes(size)
        dut.i_csum_en.value = int(enable)
        dut.i_csum_start.value = start
        dut.i_csum_offset.value = offset
        expected.append(
            wire_frame(csum_reference(payload, start, offset) if enable else payload)
        )
        await bench.packet(payload)
    # A frame whose words sum to 0xffff has no all-zero result: it goes out as 0xffff.
    ones = bytearray(40)
    ones[10:12] = b"\xff\xff"
    dut.i_csum_en.value = 1
    dut.i_csum_start.value = 4
    dut.i_csum_offset.value = 6
    expected.append(wire_frame(bytes(ones)))
    await bench.packet(bytes(ones))
    await bench.drain(len(expected))
    dut.i_csum_en.value = 0
    assert bench.frames == expected
    assert bench.drops == 0


def pause_packet(quanta: int) -> bytes:
    """Build the NIC's three-beat PAUSE before padding and FCS."""
    return bytes.fromhex("0180c200000102112233445588080001") + quanta.to_bytes(2, "big")


@cocotb.test()
@cocotb.parametrize(held=[1, 2])
async def pause_bypasses_held_checksums(dut: Any, held: int) -> None:
    """Keep each held packet's checksum intact as local PAUSE packets pass."""
    bench = TxBench(dut)
    await bench.reset()
    dut.i_paused.value = 1
    expected = []
    for bank in range(held):
        body = bench.rng.randbytes(81 + bank)
        dut.i_csum_en.value = 1
        dut.i_csum_start.value = 2
        dut.i_csum_offset.value = 4 + 2 * bank
        expected.append(wire_frame(csum_reference(body, 2, 4 + 2 * bank)))
        await bench.packet(body)
    assert not bench.frames and bench.partial is None

    dut.i_csum_en.value = 0
    dut.i_tx_pause.value = 1
    controls = [pause_packet(0x1234), pause_packet(0x1234), pause_packet(0)]
    for packet in controls:
        await bench.packet(packet)
    dut.i_tx_pause.value = 0
    await bench.drain(len(controls))
    wire = [wire_frame(packet) for packet in controls]
    assert bench.frames == wire

    dut.i_paused.value = 0
    tail = bench.rng.randbytes(115)
    await bench.packet(tail)
    await bench.drain(len(controls) + held + 1)
    assert bench.frames == wire + expected + [wire_frame(tail)]
    assert bench.drops == 0


@cocotb.test()
async def pause_at_gap_with_full_banks(dut: Any) -> None:
    """Fill the final bank in the gap and release the hold mid-control packet."""
    bench = TxBench(dut)
    await bench.reset()
    first, second, third = (bench.rng.randbytes(n) for n in (256, 73, 8))
    await bench.packet(first)
    await bench.packet(second)
    for _ in range(48):
        if bench.frames:
            break
        await bench.cycle(enable=True)
    assert bench.frames == [wire_frame(first)]
    # The first gap word accepts the short third packet. Even before the
    # hold rises the upstream stage must leave room for a local request.
    beat = (int.from_bytes(third, "little"), 255, 1, 0)
    assert not await bench.cycle(beat, enable=False)
    assert int(dut.o_tx_no_prefetch.value)
    assert await bench.cycle(beat, enable=True)
    dut.i_paused.value = 1
    for _ in range(5):
        await bench.cycle(enable=True)
        assert int(dut.o_tx_no_prefetch.value)
    dut.i_tx_pause.value = 1
    control = pause_packet(0x2345)
    await bench.beat(int.from_bytes(control[:8], "little"))
    dut.i_paused.value = 0
    await bench.beat(int.from_bytes(control[8:16], "little"))
    await bench.beat(int.from_bytes(control[16:], "little"), 3, last=True)
    dut.i_tx_pause.value = 0
    await bench.drain(4)
    assert bench.frames == [wire_frame(p) for p in (first, second, control, third)]
    assert bench.drops == 0


@cocotb.test()
async def malformed_abort_oversize_and_recovery(dut: Any) -> None:
    """Require invalid packets to disappear completely and recover cleanly."""
    bench = TxBench(dut, 0xBAD)
    await bench.reset()
    expected = []
    rejected = 0
    for keep in [0, 0x55, 0xFE, 0x80]:
        await bench.beat(0xDEADBEEF, keep, True)
        rejected += 1
    for bad_keep in [0, 0x0F, 0x7F]:
        await bench.beat(0x0102030405060708, bad_keep)
        await bench.beat(0, 0xFF)
        await bench.beat(0, 0x01, True)
        rejected += 1
    for aborted_beat in [0, 1, 7]:
        await bench.packet(bytes(range(64)), user_beat=aborted_beat)
        rejected += 1
    await bench.packet(bench.rng.randbytes(MAX_FRAME_BYTES + 65))
    rejected += 1
    for size in [1, 60, 61, min(1000, MAX_FRAME_BYTES)]:
        payload = bench.rng.randbytes(size)
        await bench.packet(payload)
        expected.append(wire_frame(payload))
    await bench.drain(len(expected))
    assert bench.frames == expected, "rejected packet leaked onto wire"
    assert bench.drops == rejected


@cocotb.test()
async def back_to_back_packets_exercise_both_buffers(dut: Any) -> None:
    """Saturate ingress while checking queue order and wire continuity."""
    bench = TxBench(dut, 0xB0FF)
    await bench.reset()
    expected = []
    # Framing overhead makes small packets fill both buffers and force
    # backpressure despite continuous wire output.
    for index in range(50):
        payload = bytes([index]) * 8
        expected.append(wire_frame(payload))
        await bench.packet(payload, stall=False)
    await bench.drain(len(expected))
    assert bench.frames == expected
    assert bench.stalled > 100
    assert bench.drops == 0


@cocotb.test()
async def reset_discards_partial_queued_and_transmitting_frames(
    dut: Any,
) -> None:
    """Reset ingress and transmission state without leaking stale packets."""
    bench = TxBench(dut, 0xAE5E7)
    await bench.reset()
    # Reset with an unfinished AXIS packet.
    await bench.beat(0x1234567890ABCDEF)
    assert not await bench.cycle((0xBADC0DE, 0xFF, 1, 0), reset=True, enable=True)
    for _ in range(30):
        await bench.cycle()
    assert not bench.frames
    # Reset while wire output is active and the other input buffer is occupied.
    await bench.packet(bytes(range(200)), stall=False)
    for _ in range(20):
        if bench.partial is not None:
            break
        await bench.cycle(enable=True)
    assert bench.partial is not None
    await bench.beat(0xFEDCBA9876543210, last=True)
    await bench.cycle(reset=True, enable=False)
    for _ in range(100):
        await bench.cycle()
    assert not bench.frames
    expected = bytes(range(101))
    await bench.packet(expected)
    await bench.drain(1)
    assert bench.frames == [wire_frame(expected)]
    assert bench.drops == 0
