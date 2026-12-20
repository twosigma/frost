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

"""Check receive PCS timing at the gearbox and XGMII ports."""

from collections.abc import Iterator
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.boundary import Bins
from net10g.test_codec import encode_reference
from net10g.test_scrambler import SerialReference
from net10g.test_sequence import WORDS, next_state

LOCAL_FAULT = (0x0100009C0100009C, 0x11, 0)
WINDOW = 20142


def _trace() -> Iterator[tuple[str, bool, bool, bool]]:
    """Specify the post-edge lock and BER levels and pre-edge slip by construction.

    A dash is an invalid cycle on the block interface, ! drops signal,
    B has a legal header but unknown type, 0 and 3 are invalid headers.
    """

    def run(
        symbols: str, locked: bool = True, ber: bool = False
    ) -> Iterator[tuple[str, bool, bool, bool]]:
        for symbol in symbols:
            yield symbol, locked, ber, False

    def acquire() -> Iterator[tuple[str, bool, bool, bool]]:
        yield from run("C" * 31 + "--" + "C" * 32, False)
        yield "C", True, False, False

    # Slip after 63 good candidates, and again at the new phase.
    yield from run("C" * 63 + "-", False)
    yield "0", False, False, True
    yield "3", False, False, True
    yield from acquire()

    # Fifteen errors at the end of one lock window and a sixteenth in
    # the next. Only BER trips. Include both legal and broken /T/ lookahead.
    traffic = "CCS-DDT--CCB-CCSDT-DCCCC"
    first = traffic + "C" * (49 - len(traffic.replace("-", ""))) + "03" * 7 + "0"
    yield from run(first)
    yield from run("3" + "C" * (WINDOW - len(first) - 1), ber=True)
    # A whole window with just 15 errors clears BER on its final clock,
    # even with no candidate on that clock.
    yield from run("03" * 7 + "0" + "C" * (WINDOW - 16), ber=True)
    yield from run("-" + traffic)

    # Lose signal with a pending terminate and reacquire from scratch.
    yield from run("SDT-")
    yield from run("!!", False)
    yield from acquire()
    # The 16th error is exactly block 64. Invalid cycles count toward
    # BER time but never toward the block count. The BER monitor observes
    # the previous lock level and clears one clock after loss.
    yield from run("03" * 7 + "0" + "C" * 48 + "--")
    yield "3", False, True, True
    yield from run("-", False)
    yield from acquire()
    yield from run(traffic + "CC--")


@cocotb.test()
async def lock_and_ber_recovery(dut: Any) -> None:
    """Check every candidate, fault word and qualified output through recovery."""
    bins = Bins("pcs_rx", _trace())
    dut.i_rst.value = 1
    dut.i_signal_ok.value = dut.i_block_valid.value = dut.i_block.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    serial = SerialReference()
    previous_ok = False
    state = "C"
    pending = due = None
    for cycle, key in enumerate(_trace()):
        symbol, locked, ber, slip = key
        signal = symbol != "!"
        valid = symbol != "-"
        kind = "E" if symbol in "03B" else symbol
        # Keep the payload a legal idle when corrupting only the header.
        # The decoder must supply the error characters itself.
        data, ctrl, _ = WORDS.get(symbol, WORDS["C"])
        if kind == "D":
            data = bins.rng.getrandbits(64)
        payload, header, _ = encode_reference(list(data.to_bytes(8, "little")), ctrl)
        if symbol == "B":
            payload = 0  # Reserved block type with control header.
        if symbol in "03":
            header = int(symbol)
        if not signal:
            serial = SerialReference()
        dut.i_signal_ok.value = signal
        dut.i_block_valid.value = valid
        dut.i_block.value = (
            ((serial.word(payload) << 2) | header) if signal and valid else 0
        )
        await ReadOnly()
        assert bool(dut.o_slip.value) == slip, (cycle, key)
        bins.accept(key)

        # Lookahead consumes a pair of enabled candidates. Its result is
        # due one clock after the second, even if that clock is a gap.
        ok = signal and locked and not ber
        expected = due
        due = None
        if not ok:
            expected = LOCAL_FAULT if valid or not signal else None
            state, pending = "C", None
        elif previous_ok and valid:
            if pending is not None:
                prior, word = pending
                state = next_state(state, prior, kind)
                due = WORDS["E"] if state == "E" else word
            pending = (kind, (data, ctrl, 0))
        previous_ok = ok

        await FallingEdge(dut.i_clk)
        assert bool(dut.o_locked.value) == locked, (cycle, key)
        assert bool(dut.o_high_ber.value) == ber, (cycle, key)
        assert bool(dut.o_xgmii_valid.value) == (expected is not None), (cycle, key)
        assert bool(dut.o_bad_block.value) == bool(expected and expected[2]), (
            cycle,
            key,
        )
        if expected is None:
            bins.check(key, int(dut.o_xgmii_valid.value), 0)
        else:
            assert int(dut.o_xgmii_ctrl.value) == expected[1], (cycle, key)
            bins.check(key, int(dut.o_xgmii_data.value), expected[0])
    bins.report()
