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

"""Exercise $readmemh and both ports without relying on contents of image holes."""

from typing import Any

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import Timer

from cocotb_tests.boundary import Bins


@cocotb.test(timeout_time=10, timeout_unit="us")
async def image_and_overwrites(dut: Any) -> None:
    """Read every sentinel before clocking and check both sides of each write."""
    width = len(dut.i_write_data)
    depth = 1 << len(dut.i_write_address)
    # Independent constants, including the two sides of the top address bit.
    if depth == 2:
        expected = {0: 0x80ABCDEF, 1: 0x76543210}
    elif width == 1:
        expected = {0: 1, 1: 0, 4095: 0, 4096: 1, 8190: 0, 8191: 1}
    else:
        expected = {
            0: 0x80ABCDEF,
            1: 0x76543210,
            4095: 0x5A5AC33C,
            4096: 0xA5A53CC3,
            8190: 0x00FFFF00,
            8191: 0xF000000D,
        }
    assert max(expected) == depth - 1
    mask = (1 << width) - 1
    rows = list(expected)
    phases = ("initial", "disabled", "overwrite", "held", "other", "final")
    bins = Bins("sdp_dist_ram_init", [(phase, row) for phase in phases for row in rows])
    # Preserve the preloaded image through a possible time-zero clock edge.
    dut.i_clk.value = Immediate(0)
    dut.i_write_enable.value = Immediate(0)
    dut.i_write_address.value = 0
    dut.i_write_data.value = 0

    for phase in phases:
        bins.rng.shuffle(rows)
        for index, row in enumerate(rows):
            read = rows[index - 1] if phase == "other" else row
            key = (phase, row)
            dut.i_read_address.value = read
            dut.i_write_address.value = row
            dut.i_write_data.value = mask ^ expected[row]
            enabled = phase in ("overwrite", "other")
            dut.i_write_enable.value = int(enabled)
            await Timer(1, unit="ns")
            # Asynchronous reads must already match, even during a collision.
            assert int(dut.o_read_data.value) == expected[read], ("before", key)
            if phase not in ("initial", "final"):
                dut.i_clk.value = 1
                await Timer(1, unit="ns")
                assert int(dut.i_write_enable.value) == enabled
                if enabled:
                    expected[row] ^= mask
                dut.i_clk.value = 0
            bins.accept(key)
            bins.check(key, int(dut.o_read_data.value), expected[read])
    bins.report()
