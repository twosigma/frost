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

"""Check each bimodal prediction at the F0 sampling edge and after training."""

from random import Random
from typing import Any

import cocotb
from cocotb.triggers import Timer


@cocotb.test()
async def test_banked_predictions(dut: Any) -> None:
    """Exercise both word parities, training collisions, saturation and row wrap."""
    rows = 256
    entries = 4 * rows
    banks = [[0] * rows for _ in range(4)]
    assert len(dut.i_update_idx) == 10

    def check_window(pc: int) -> int:
        # Address the halfwords independently of the hardware's bank mux.
        first = (pc & ~3) // 2
        expected = 0
        for lane in range(4):
            row, bank = divmod((first + lane) % entries, 4)
            expected |= (banks[bank][row] >= 2) << lane
        actual = int(dut.o_taken.value)
        assert actual == expected, (
            f"pc={pc:#x} taken={actual:04b} expected={expected:04b}"
        )
        return actual

    async def cycle(
        pc: int, index: int, taken: bool, *, valid: bool = True, reset: bool = False
    ) -> int:
        dut.i_clk.value = 0
        dut.i_rst.value = reset
        dut.i_pc.value = pc
        dut.i_pc_even_dir_idx.value = ((pc + 4) // 8) % rows
        dut.i_update_valid.value = valid
        dut.i_update_idx.value = index
        dut.i_update_taken.value = taken
        await Timer(1, unit="ns")
        check_window(pc)
        dut.i_clk.value = 1
        if valid:
            row, bank = divmod(index, 4)
            count = banks[bank][row]
            banks[bank][row] = min(3, count + 1) if taken else max(0, count - 1)
        await Timer(1, unit="ns")
        return check_window(pc)

    # Both RAM copies may start arbitrary. Drive them to zero through the
    # commit port before comparing predictions, without relying on reset.
    dut.i_rst.value = 1
    dut.i_pc.value = 0
    dut.i_pc_even_dir_idx.value = 0
    dut.i_update_valid.value = 1
    dut.i_update_taken.value = 0
    for index in range(entries):
        dut.i_update_idx.value = index
        for _ in range(3):
            dut.i_clk.value = 0
            await Timer(1, unit="ns")
            dut.i_clk.value = 1
            await Timer(1, unit="ns")
            dut.i_rst.value = 0

    for pc, order in (
        (0x350, (0, 1, 2, 3)),
        (0x354, (2, 3, 0, 1)),
        (0x7FC, (2, 3, 0, 1)),
    ):
        for bank in range(4):
            lane = order.index(bank)
            index = (pc // 2 + lane) % entries
            assert index % 4 == bank
            # A disabled write at the threshold must have no effect. The
            # next write is valid even on reset. A high PC alias starting
            # at the upper parcel must still report the whole word pair.
            await cycle(pc, index, True)
            await cycle(pc, index, True, valid=False)
            assert await cycle(pc, index, True, reset=True) == 1 << lane
            alias = (1 << 48) + pc + 2
            assert await cycle(alias, index, True) == 1 << lane
            await cycle(pc, index, True)
            # Same bank, different row. The update RAM must supply the
            # counter at the write address, even when the lookup sees 3.
            other = index ^ (entries // 2)
            await cycle(pc, other, True)
            await cycle(pc ^ entries, other, False)
            for _ in range(4):
                await cycle(alias, index, False)

    # Mix adjacent writes, exact aliases and unrelated rows. Finish by
    # observing every counter, including writes outside the lookup window.
    rng = Random(0xD1_4B)
    for _ in range(4096):
        pc = rng.getrandbits(63) << 1
        first = (pc & ~3) // 2
        index = rng.choice((first + rng.randrange(4), rng.randrange(entries)))
        await cycle(
            pc, index % entries, bool(rng.getrandbits(1)), valid=rng.randrange(8) != 0
        )
    for pc in range(0, 2 * entries, 4):
        await cycle(pc, 0, False, valid=False)
