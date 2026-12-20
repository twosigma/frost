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

"""MAC commit tags and host-side PAUSE filtering across FIFO stalls."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.boundary import Bins

GROUP = bytes.fromhex("01 80 c2 00 00 01")
STATION = bytes.fromhex("02 11 22 33 44 55")
OTHER = bytes.fromhex("02 aa bb cc dd ee")
PAUSE = bytes.fromhex("88 08 00 01")


def _beats(frame: bytes) -> list[int]:
    words = []
    for offset in range(0, len(frame), 8):
        part = frame[offset : offset + 8]
        code = (8 if offset + 8 >= len(frame) else 0) | (len(part) - 1)
        words.append((code << 64) | int.from_bytes(part.ljust(8, b"\xed"), "little"))
    return words


@cocotb.test()
async def committed_frames(dut: Any) -> None:
    """Filter using the saved destination and forward every other beat in order."""
    # Station at commit is STATION. The live address can change before
    # delivery. Expected intervals are explicit, independent of the tagger.
    cases = [
        ("group", GROUP, PAUSE, 0x1234, 60, STATION, 0x1234),
        ("wrong type", GROUP, b"\x88\x09\x00\x01", 5, 63, STATION, None),
        ("was station", STATION, PAUSE, 0xA501, 65, OTHER, 0xA501),
        ("now station", OTHER, PAUSE, 0xABCD, 70, OTHER, None),
        ("other", OTHER, PAUSE, 32, 60, STATION, None),
        ("wrong opcode", STATION, b"\x88\x08\x01\x00", 3, 64, STATION, None),
        ("short type", GROUP, PAUSE, 1, 13, STATION, None),
        ("short opcode", STATION, PAUSE, 2, 15, STATION, None),
        ("short time", GROUP, PAUSE, 3, 17, STATION, None),
        ("ordinary", OTHER, b"\x08\x00\x00\x01", 4, 79, STATION, None),
        ("resume", STATION, PAUSE, 0, 60, STATION, 0),
        ("back to back", GROUP, PAUSE, 0x80FE, 60, STATION, 0x80FE),
    ]
    bins = Bins("pause_rx", [case[0] for case in cases])
    dut.i_rst.value = 1
    dut.i_tx_en.value = 1
    dut.i_high_water.value = 12
    dut.i_low_water.value = 4
    dut.i_occupancy.value = 0
    dut.i_mac.value = int.from_bytes(STATION, "little")
    dut.i_m_valid.value = dut.i_m_code.value = dut.i_m_data.value = 0
    dut.i_f_ready.value = dut.i_pause_header.value = dut.i_is_pause.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    # The MAC publishes only complete good frames. Interrupt a tagged
    # transfer before EOF with reset, including the interval beat.
    dut.i_m_valid.value = dut.i_pause_header.value = dut.i_is_pause.value = 1
    for word in _beats(GROUP + OTHER + PAUSE + b"\x55\xaa" + bytes(42))[:3]:
        dut.i_m_data.value = word & (2**64 - 1)
        dut.i_m_code.value = word >> 64
        await ReadOnly()
        assert dut.o_m_ready.value and not dut.o_f_valid.value
        await FallingEdge(dut.i_clk)
        assert not dut.o_pause_ev.value and not dut.o_pause_tog.value
        assert not dut.o_pause_interval.value
    dut.i_rst.value = 1
    dut.i_m_valid.value = 0
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    interval = toggle = 0
    for name, dest, opcode, quanta, length, live, expected in cases:
        body = dest + OTHER + opcode + quanta.to_bytes(2, "big")
        frame = (body + bins.rng.randbytes(length))[:length]
        words = _beats(frame)
        # Model the external commit metadata. Truncated untagged prefixes
        # probe the hold path outside the MAC's minimum-length guarantee.
        header = frame[12:16] == PAUSE and len(frame) >= 60
        matched = header and frame[:6] in (GROUP, STATION)
        dut.i_mac.value = int.from_bytes(live, "little")
        dut.i_pause_header.value = header
        dut.i_is_pause.value = matched
        sent = 0
        received: list[int] = []
        stalled = None
        bubble = False
        for cycle in range(8 * len(words) + 8):
            ready = cycle >= 5 and cycle % 4 != 2
            dut.i_f_ready.value = ready
            dut.i_m_valid.value = not bubble
            dut.i_m_data.value = words[sent] & (2**64 - 1)
            dut.i_m_code.value = words[sent] >> 64
            await ReadOnly()
            accepted = not bubble and bool(dut.o_m_ready.value)
            if cycle == 0:
                # A saved PAUSE nonmatch bypasses even a new live match.
                assert accepted == (matched if header else dest in (GROUP, live)), name
            if stalled is not None:
                assert dut.o_f_valid.value and int(dut.o_f_word.value) == stalled
            stalled = None
            if dut.o_f_valid.value:
                assert expected is None and len(received) <= sent, name
                actual = int(dut.o_f_word.value)
                assert actual == words[len(received)], (name, sent, received)
                if ready:
                    received.append(actual)
                else:
                    stalled = actual
            if accepted:
                if sent == 0:
                    bins.accept(name)
                sent += 1
            bubble = accepted and sent in (1, 3)
            event = sent == len(words) and expected is not None
            if event:
                toggle ^= 1
                interval = quanta
            await FallingEdge(dut.i_clk)
            assert bool(dut.o_pause_ev.value) == event, (name, sent)
            assert int(dut.o_pause_tog.value) == toggle
            assert int(dut.o_pause_interval.value) == interval
            if sent == len(words):
                break
        else:
            raise AssertionError((name, sent, len(received)))

        if expected is None:
            assert received == words
            bins.check(name, len(received), len(words))
        else:
            assert not received
            bins.check(name, int(dut.o_pause_interval.value), expected)

    dut.i_m_valid.value = 0
    dut.i_f_ready.value = 1
    await FallingEdge(dut.i_clk)
    assert not dut.o_f_valid.value and not dut.o_pause_ev.value
    assert int(dut.o_pause_interval.value) == interval
    bins.report()
