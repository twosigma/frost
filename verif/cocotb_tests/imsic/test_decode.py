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

"""Drive the qualified word-store input of imsic_decode on consecutive edges."""

from itertools import product
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

BASES = (0x48000000, 0x48100000)


@cocotb.test(timeout_time=50, timeout_unit="us")
async def registered_stores(dut: Any) -> None:
    """Check both sides of the register against a table of implemented words."""
    harts = int(dut.NUM_HARTS.value)
    last = int(dut.NUM_IDS.value)
    assert (harts, last) in ((3, 191), (4, 2047))
    words = {
        base + 4096 * h + offset: (h, level, be)
        for level, base in enumerate(BASES)
        for h in range(harts)
        for offset, be in ((0, False), (4, True))
    }
    seen = set()
    pending: tuple[int, int, int] | None = None

    def check(expected: tuple[int, int, int]) -> None:
        valid, level, identity = expected
        assert int(dut.o_msi_valid.value) == valid, expected
        assert int(dut.o_msi_level.value) == level, expected
        if valid:
            assert int(dut.o_msi_id.value) == identity, expected

    async def store(
        addr: int, data: int, enable: bool = True, reset: bool = False
    ) -> None:
        nonlocal pending
        await FallingEdge(dut.i_clk)
        dut.i_rst.value = int(reset)
        dut.i_wr_en.value = int(enable)
        dut.i_wr_addr.value = addr
        dut.i_wr_data.value = data
        await Timer(1, unit="ns")
        if pending is not None:
            check(pending)
        pending = (0, 0, 0)
        if enable and not reset and addr in words:
            hart, level, be = words[addr]
            identity = int.from_bytes(
                data.to_bytes(4, "little"), "big" if be else "little"
            )
            if 1 <= identity <= last:
                pending = (1 << hart, level << hart, identity)
        await RisingEdge(dut.i_clk)
        await ReadOnly()
        check(pending)
        if pending[0]:
            seen.add((addr, pending[2]))

    dut.i_rst.value = 1
    dut.i_wr_en.value = 0
    dut.i_wr_addr.value = dut.i_wr_data.value = 0
    Clock(dut.i_clk, 10, unit="ns").start()
    await store(BASES[0], 1, reset=True)
    legal = sorted(
        {1, last - 1, last} | {i for i in range(1, last) if i % 64 in (0, 63)}
    )
    # Alternate pages and levels without idle edges. Use a swapped payload
    # that would be legal in the other register as a rejection control.
    for identity, h, offset, base in product(
        (*legal, 0, last + 1, 2049, 0x80000001), range(harts + 1), (0, 4), BASES
    ):
        data = (
            identity
            if offset == 0
            else int.from_bytes(identity.to_bytes(4, "big"), "little")
        )
        await store(base + 4096 * h + offset, data)

    # Change both the destination and the identity on consecutive writes.
    # A stale ID would be hidden when all pages receive the same payload.
    for h in range(harts):
        await store(BASES[0] + 4096 * h, last)
        await store(BASES[1] + 4096 * h + 4, 1 << 24)
        await store(BASES[1] + 4096 * h + 4, 63 << 24)
    for addr, (_, _, be) in words.items():
        data = 1 << 24 if be else 1
        await store(addr, data)
        await store(addr, data, reset=True)
        await store(addr, data, enable=False)
        await store(addr, 1 if be else 1 << 24)
        await store(addr + 8, data)
        await store((addr & ~4095) + 4092, 1)
    for base in BASES:
        for addr in (base - 4096, base + 4 * 4096, base ^ (1 << 31)):
            await store(addr, 1)
    await store(BASES[0], 1, enable=False)
    assert seen == set(product(words, legal))
