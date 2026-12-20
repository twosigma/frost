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

"""Check the register array directly, before any consumer bypass or x0 mux."""

from typing import Any

import cocotb
from cocotb.triggers import Timer

from cocotb_tests.boundary import Bins


def _pack(values: list[int], width: int) -> int:
    return sum(value << (i * width) for i, value in enumerate(values))


@cocotb.test(timeout_time=10, timeout_unit="us")
async def register_array(dut: Any) -> None:
    """Exercise every enable mask and stall setting at each destination."""
    width = int(dut.DATA_WIDTH.value)
    depth = int(dut.DEPTH.value)
    addr_bits = (depth - 1).bit_length()
    reads = int(dut.NUM_READ_PORTS.value)
    writes = int(dut.NUM_WRITE_PORTS.value)
    protected = bool(dut.HARDWIRE_ZERO.value)
    mask = (1 << width) - 1
    cases = [
        (row, enables, stall, collide)
        for row in range(depth)
        for enables in range(1 << writes)
        for stall in (0, 1)
        for collide in ((False, True) if writes > 1 else (False,))
    ]
    bins = Bins("generic_regfile", cases)
    bins.rng.shuffle(cases)
    dut.i_clk.value = 0
    dut.i_read_addr.value = 0
    dut.i_write_enable.value = 0
    dut.i_stall.value = 0
    await Timer(1, unit="ns")
    # Protected row zero is unspecified. Each physical read copy must keep
    # its own initial value through attempted writes, including random start.
    initial = int(dut.o_read_data.value)
    zero = [(initial >> (port * width)) & mask for port in range(reads)]
    registers = [0] * depth

    def expected(addrs: list[int]) -> int:
        return _pack(
            [
                zero[port] if protected and addr == 0 else registers[addr]
                for port, addr in enumerate(addrs)
            ],
            width,
        )

    # Establish every writable row before the first scoreboard comparison.
    for row in range(depth):
        registers[row] = bins.rng.getrandbits(width)
        dut.i_write_addr.value = row
        dut.i_write_data.value = registers[row]
        dut.i_write_enable.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0

    for key in cases:
        row, enables, stall, collide = key
        destinations = [row if collide else (row + i) % depth for i in range(writes)]
        # The two colliding values differ from each other and the old word.
        data = [registers[addr] ^ (mask >> i) for i, addr in enumerate(destinations)]
        if collide:
            addrs = [row] * reads
        else:
            addrs = destinations + [
                bins.rng.randrange(depth) for _ in range(reads - writes)
            ]
            bins.rng.shuffle(addrs)
        dut.i_read_addr.value = _pack(addrs, addr_bits)
        dut.i_write_addr.value = _pack(destinations, addr_bits)
        dut.i_write_data.value = _pack(data, width)
        dut.i_write_enable.value = enables
        dut.i_stall.value = stall
        await Timer(1, unit="ns")
        assert int(dut.o_read_data.value) == expected(addrs), ("before", key, addrs)
        active = 0 if dut.i_stall.value else int(dut.i_write_enable.value)
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        bins.accept(key)
        # One logical array. Applying writes in ascending order leaves the
        # highest enabled writer at each destination.
        for port, addr in enumerate(destinations):
            if active & (1 << port) and (addr or not protected):
                registers[addr] = data[port]
        bins.check(key, int(dut.o_read_data.value), expected(addrs))
        dut.i_clk.value = 0

    # Rotate the full address space through every port with the clock idle.
    dut.i_write_enable.value = 0
    for row in range(depth):
        addrs = [(row + port) % depth for port in range(reads)]
        dut.i_read_addr.value = _pack(addrs, addr_bits)
        await Timer(1, unit="ns")
        assert int(dut.o_read_data.value) == expected(addrs), ("final", addrs)
    bins.report()
