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

"""Read both parity banks independently of the parent fetch and write quarantine."""

from pathlib import Path
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.handle import Immediate
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from cocotb_tests.boundary import Bins
from cocotb_tests.predecode import test_imem_predecode_fast_replica as reference

Case = tuple[str, int] | tuple[str, int, int]


def _scalar(word: int) -> int:
    """Use the parent bench's software decoder in the fixture's lane order."""
    return sum(
        reference._expected_scalar_replica(word, bit) << lane
        for lane, bit in enumerate(reference.SCALAR_REPLICA_BITS.values())
    )


@cocotb.test(timeout_time=10, timeout_unit="us")
async def scalar_overlay(dut: Any) -> None:
    """Test sparse image loading, registered selection and write isolation."""
    image = reference._GENERATOR.parse_verilog_hex(Path(__file__).with_name("sb.mem"))
    words = [image.get(i, 0) for i in range(16)]
    rows = range(4)
    patterns = (0x00010001, 0x00730073, 0x00130013)
    cases: list[Case] = [("initial", row) for row in rows]
    cases += [(phase, row) for row in (4, 7, 2) for phase in ("miss", "repeat", "hold")]
    cases += [("alias", index) for index in range(8, 16)]
    cases += [("program", index, word) for index in range(8) for word in patterns]
    bins = Bins("imem_sideband_scalar_bank", cases)

    # A randomized high clock can capture inputs before queued writes settle.
    dut.i_write_clk.value = Immediate(0)
    dut.i_write_enable.value = Immediate(0)
    dut.i_read_clk.value = Immediate(0)
    dut.i_write_address.value = 0
    dut.i_write_word.value = 0
    dut.i_read_enable.value = 0
    dut.i_read_address.value = 0
    dut.i_read_overlay_hit.value = 0
    dut.i_slow_words.value = 0
    Clock(dut.i_write_clk, 7, unit="ns").start(start_high=False)
    await Timer(250, unit="ps")  # Separate all read and write edges.
    Clock(dut.i_read_clk, 11, unit="ns").start(start_high=False)

    previous = (patterns[1], patterns[0])
    held: int | None = None

    async def read(key: Case, row: int, *, hit: bool, enable: bool = True) -> None:
        nonlocal previous, held
        await FallingEdge(dut.i_read_clk)
        dut.i_read_address.value = row
        dut.i_read_enable.value = int(enable)
        dut.i_read_overlay_hit.value = int(hit)
        dut.i_slow_words.value = previous[0] | (previous[1] << 32)
        await Timer(1, unit="ns")
        if held is not None:
            assert int(dut.o_read_data.value) == held, ("before", key)
        await RisingEdge(dut.i_read_clk)
        bins.accept(key)
        if dut.i_read_enable.value:
            pair = (words[2 * row], words[2 * row + 1])
            even, odd = pair if hit else previous
            held = _scalar(even) | (_scalar(odd) << 7)
            previous = pair
        await ReadOnly()
        assert held is not None
        bins.check(key, int(dut.o_read_data.value), held)

    for row in rows:
        await read(("initial", row), row, hit=True)

    # Mixed windows can select fallback even for an in-range row.
    for row in (4, 7, 2):
        await read(("miss", row), row, hit=False)
        await read(("repeat", row), row, hit=False)
        await read(("hold", row), (row + 1) % 4, hit=True, enable=False)

    async def program(index: int, word: int) -> None:
        # A write strobe is shorter than a read period. Some writes see no
        # read edge at all. Keep reads disabled until the write has settled.
        await FallingEdge(dut.i_write_clk)
        dut.i_write_address.value = index // 2
        dut.i_write_enable.value = 1 << (index % 2)
        dut.i_write_word.value = word
        await RisingEdge(dut.i_write_clk)
        assert int(dut.i_write_enable.value) == 1 << (index % 2)
        words[index] = word
        await FallingEdge(dut.i_write_clk)
        dut.i_write_enable.value = 0

    # High writes must not modify their low aliases. Choose data whose
    # predicate vector differs from the stored vector in the selected bank.
    for index in range(8, 16):
        word = next(w for w in patterns if _scalar(w) != _scalar(words[index - 8]))
        await program(index, word)
        await read(("alias", index), (index - 8) // 2, hit=True)
        await FallingEdge(dut.i_read_clk)
        dut.i_read_enable.value = 0

    changed = 0
    for index in range(8):
        for word in patterns:
            before = _scalar(words[index])
            await program(index, word)
            await read(("program", index, word), index // 2, hit=True)
            changed |= (before ^ _scalar(word)) << (7 * (index % 2))
            await FallingEdge(dut.i_read_clk)
            dut.i_read_enable.value = 0
    assert changed == 0x3FFF, "each programmed predicate must change in both banks"
    bins.report()
