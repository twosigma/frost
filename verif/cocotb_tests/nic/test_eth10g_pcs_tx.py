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

"""Compare the elastic PCS with the Ethernet table and bit-serial wire model."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly

from cocotb_tests.boundary import Bins
from net10g.test_codec import FORMATS, encode_reference, pack_octets, random_lanes
from net10g.test_scrambler import SerialReference


@cocotb.test()
async def elastic_blocks(dut: Any) -> None:
    """Hold every control format, data and malformed words through sink stalls."""
    keys = [
        (rep, kind)
        for rep in range(8)
        for fmt in FORMATS
        for kind in (fmt[0], "data", "illegal")
    ]
    bins = Bins("pcs_tx", keys)
    words = []
    for _ in range(8):
        for fmt in FORMATS:
            ctrl = sum((c != "D") << i for i, c in enumerate(fmt[1]))
            words.append((random_lanes(fmt, bins.rng), ctrl))
            words.append((list(bins.rng.randbytes(8)), 0))
            # A lone control in lane 1 is never representable.
            words.append((list(bins.rng.randbytes(8)), 2))

    dut.i_rst.value = 1
    dut.i_block_ready.value = 0
    dut.i_xgmii_data.value = dut.i_xgmii_ctrl.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await FallingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0

    serial = SerialReference()
    sent = taken = bad = 0
    stalled_kinds = set()
    pending = None
    # A ready source always supplies a word, including on the last pop.
    words.append(([7] * 8, 255))
    for cycle in range(8 * len(words)):
        lanes, ctrl = words[sent]
        dut.i_xgmii_data.value = pack_octets(lanes)
        dut.i_xgmii_ctrl.value = ctrl
        ready = cycle % 9 in (2, 3, 6, 8)
        dut.i_block_ready.value = ready
        await ReadOnly()

        valid = bool(dut.o_block_valid.value)
        accept = bool(dut.o_xgmii_ready.value)
        assert valid == (pending is not None)
        assert accept == (not valid or ready)
        assert int(dut.o_bad_block.value) == bad, cycle
        if pending is not None:
            actual = int(dut.o_block.value)
            if ready:
                bins.check(keys[taken], actual, pending)
                taken += 1
            else:
                assert actual == pending, (cycle, hex(actual), hex(pending))
                stalled_kinds.add(keys[taken][1])

        bad = 0
        if accept:
            payload, header, bad = encode_reference(lanes, ctrl)
            pending = (serial.word(payload) << 2) | header
            if sent < len(keys):
                bins.accept(keys[sent])
            sent += 1
        await FallingEdge(dut.i_clk)
        if taken == len(keys):
            break
    bins.report()
    assert stalled_kinds == {kind for _, kind in keys}
    assert sent == taken + 1
    assert dut.o_block_valid.value and int(dut.o_block.value) == pending
    assert not dut.o_bad_block.value
