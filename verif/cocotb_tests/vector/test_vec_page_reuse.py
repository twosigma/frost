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

"""Check resident pages, independent read/write rights and saved page results."""

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.triggers import Timer


@dataclass(frozen=True)
class Entry:
    """One successful translation in the active address space."""

    vpn: int
    ppn: int
    permission: int


class Bench:
    """A lookup reads the previous table even when the same edge replaces it."""

    def __init__(self, dut: Any) -> None:
        """Start with an empty four-entry table and two saved lookups."""
        self.dut = dut
        self.entries: list[Entry | None] = [None] * 4
        self.result: list[Entry | None] = [None] * 2
        self.victim = 0
        self.cycle = 0

    async def step(
        self,
        *,
        reset: bool = False,
        clear: bool = False,
        fill: Entry | None = None,
        lookup: tuple[int | None, int | None] = (None, None),
        hold: int = 0,
        store: int = 0,
    ) -> int:
        """Compare every live payload and both page outputs after an edge."""
        dut = self.dut
        dut.i_rst.value = reset
        dut.i_clear.value = clear
        dut.i_fill_valid.value = int(fill is not None)
        dut.i_fill_vpn.value = fill.vpn if fill else 0
        dut.i_fill_ppn.value = fill.ppn if fill else 0
        dut.i_fill_permission.value = fill.permission if fill else 0
        dut.i_lookup.value = sum(1 << p for p in range(2) if lookup[p] is not None)
        dut.i_lookup_vpn0.value = lookup[0] or 0
        dut.i_lookup_vpn1.value = lookup[1] or 0
        dut.i_store.value = store
        dut.i_hold.value = hold
        if reset or clear:
            self.entries = [None] * 4
            self.result = [None] * 2
            self.victim = 0
        else:
            by_page = {e.vpn: e for e in self.entries if e}
            for p, vpn in enumerate(lookup):
                if vpn is not None:
                    self.result[p] = by_page.get(vpn)
                elif not (hold >> p) & 1:
                    self.result[p] = None
            if fill:
                for s, e in enumerate(self.entries):
                    if e and e.vpn == fill.vpn:
                        self.entries[s] = None
                self.entries[self.victim] = fill
                self.victim = (self.victim + 1) % 4
        await Timer(1, unit="ns")
        dut.i_clk.value = 1
        await Timer(1, unit="ns")
        dut.i_clk.value = 0
        await Timer(1, unit="ns")
        self.cycle += 1
        assert int(dut.o_victim.value) == self.victim, self.cycle
        assert _entries(dut) == self.entries, self.cycle
        hit = int(dut.o_hit.value)
        for p, out in enumerate((dut.o_ppn0, dut.o_ppn1)):
            entry = self.result[p]
            expected = (entry.permission >> store) & 1 if entry else 0
            assert (hit >> p) & 1 == expected, (self.cycle, p, entry, store)
            if expected:
                assert entry and int(out.value) == entry.ppn, (self.cycle, p, entry)
        return hit


def _entries(dut: Any) -> list[Entry | None]:
    """Unpack the observation ports using the actual configured PPN width."""

    def item(port: Any, index: int) -> int:
        width = len(port) // 4
        return (int(port.value) >> (width * index)) & ((1 << width) - 1)

    return [
        Entry(item(dut.o_vpn, i), item(dut.o_frame, i), item(dut.o_permission, i))
        if item(dut.o_valid, i)
        else None
        for i in range(4)
    ]


@cocotb.test()
async def test_vec_page_reuse_directed(dut: Any) -> None:
    """Check full-width entries, eviction, refills, rights, and clear races."""
    b = Bench(dut)
    dut.i_clk.value = 0
    await b.step(reset=True)
    for i in range(4):
        await b.step(fill=Entry(0x400 + i, 0x83000 + i, 1 if i == 0 else 3))
    # All four pages remain resident across an idle gap.
    for _ in range(12):
        await b.step()
    assert await b.step(lookup=(0x403, 0x400), store=1) == 1
    assert await b.step(hold=3) == 3
    # Page 1 copied the old victim while the fill evicted it.
    assert await b.step(lookup=(None, 0x400), fill=Entry(0x404, 0x84000, 3)) == 2
    assert await b.step(hold=2, fill=Entry(0x402, 0x85000, 2)) == 2
    assert await b.step(lookup=(0x400, 0x402)) == 0
    assert await b.step(hold=3, store=1) == 2
    assert await b.step(lookup=(0x403, 0x404), clear=True, fill=Entry(0, 0, 3)) == 0
    assert await b.step(lookup=(0, 0x403)) == 0

    # The two virtual pages differ only in the top implemented VPN bit.
    # Give them frames that differ in the top implemented PPN bit as well.
    high_vpn = 0x400 | (1 << (len(dut.i_fill_vpn) - 1))
    low_ppn = 0x30
    high_ppn = low_ppn | (1 << (len(dut.i_fill_ppn) - 1))
    await b.step(fill=Entry(0x400, low_ppn, 3))
    assert await b.step(lookup=(0x400, high_vpn)) == 1
    await b.step(fill=Entry(high_vpn, high_ppn, 3))
    assert await b.step(lookup=(0x400, high_vpn)) == 3
    assert await b.step(lookup=(high_vpn, 0x400)) == 3
    await b.step(clear=True)

    rng = random.Random(7)
    for _ in range(6000):
        await b.step(
            reset=rng.random() < 0.002,
            clear=rng.random() < 0.05,
            fill=(
                Entry(
                    0x400 + rng.randrange(6),
                    rng.randrange(1 << len(dut.i_fill_ppn)),
                    rng.randrange(4),
                )
                if rng.random() < 0.35
                else None
            ),
            lookup=(
                0x400 + rng.randrange(6) if rng.random() < 0.4 else None,
                0x400 + rng.randrange(6) if rng.random() < 0.4 else None,
            ),
            hold=rng.randrange(4),
            store=rng.randrange(2),
        )
