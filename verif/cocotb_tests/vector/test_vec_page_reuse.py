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

"""Check vec_page_reuse, the head's translation reuse, against a model.

The model keeps two entries of (page, epoch, frame), the entry a fill
replaces, and one registered result per page of an element: a lookup copies
the frame of a matching entry (entry 0 first), a hold keeps the result and any
other cycle drops it. Clearing and invalidation drop every entry and result
ahead of a fill or lookup in their cycle. A fill writes the victim slot. A
fill or a taken hit sets the next victim to the opposite slot. Directed
sequences reach the cases the head relies on (a copy that outlives its
evicted entry, a fill and an invalidation in one cycle, an epoch change)
before random traffic.
"""

import random
from dataclasses import dataclass, field
from typing import Any

import cocotb
from cocotb.triggers import Timer


async def _edge(dut: Any) -> None:
    """Advance one edge, leaving the clock low for input changes."""
    dut.i_clk.value = 1
    await Timer(1, unit="ns")
    dut.i_clk.value = 0
    await Timer(1, unit="ns")


@dataclass
class Inputs:
    """One cycle of the helper's inputs."""

    rst: int = 0
    epoch: int = 0
    clear: int = 0
    invalidate: int = 0
    fill: int = 0
    fill_vpn: int = 0
    fill_ppn: int = 0
    lookup: tuple[int, int] = (0, 0)
    hold: tuple[int, int] = (0, 0)
    vpn: tuple[int, int] = (0, 0)
    use: tuple[int, int] = (0, 0)


@dataclass
class Model:
    """Reference behavior of the two entries and the two registered results."""

    entries: list[tuple[int, int, int] | None] = field(
        default_factory=lambda: [None, None]
    )
    victim: int = 0
    hit: list[int] = field(default_factory=lambda: [0, 0])
    slot: list[int] = field(default_factory=lambda: [0, 0])
    ppn: list[int] = field(default_factory=lambda: [0, 0])

    def step(self, i: Inputs) -> None:
        """Apply one clock edge."""
        if i.rst or i.clear or i.invalidate:
            self.entries = [None, None]
            self.victim = 0
            self.hit = [0, 0]
            return
        hit, slot, ppn = list(self.hit), list(self.slot), list(self.ppn)
        for p in range(2):
            if i.lookup[p]:
                match = [
                    e is not None and e[0] == i.vpn[p] and e[1] == i.epoch
                    for e in self.entries
                ]
                hit[p] = int(any(match))
                slot[p] = 0 if match[0] else 1
                if hit[p]:
                    ppn[p] = self.entries[slot[p]][2]  # type: ignore[index]
            elif not i.hold[p]:
                hit[p] = 0
        if i.fill:
            self.entries[self.victim] = (i.fill_vpn, i.epoch, i.fill_ppn)
            self.victim ^= 1
        elif i.use[0] and self.hit[0]:
            self.victim = self.slot[0] ^ 1
        elif i.use[1] and self.hit[1]:
            self.victim = self.slot[1] ^ 1
        self.hit, self.slot, self.ppn = hit, slot, ppn


def _drive(dut: Any, i: Inputs) -> None:
    dut.i_rst.value = i.rst
    dut.i_epoch.value = i.epoch
    dut.i_clear.value = i.clear
    dut.i_invalidate.value = i.invalidate
    dut.i_fill_valid.value = i.fill
    dut.i_fill_vpn.value = i.fill_vpn
    dut.i_fill_ppn.value = i.fill_ppn
    dut.i_lookup.value = i.lookup[0] | (i.lookup[1] << 1)
    dut.i_hold.value = i.hold[0] | (i.hold[1] << 1)
    dut.i_lookup_vpn0.value = i.vpn[0]
    dut.i_lookup_vpn1.value = i.vpn[1]
    dut.i_use.value = i.use[0] | (i.use[1] << 1)


def _check(dut: Any, model: Model, where: str) -> None:
    hit = int(dut.o_hit.value)
    for p, out in enumerate((dut.o_ppn0, dut.o_ppn1)):
        assert (hit >> p) & 1 == model.hit[p], (where, p, hit, model.hit)
        if model.hit[p]:
            assert int(out.value) == model.ppn[p], (where, p, hex(int(out.value)))


class Bench:
    """Drive the helper and the model together and compare every cycle."""

    def __init__(self, dut: Any) -> None:
        """Start with an empty model and no cases seen."""
        self.dut = dut
        self.model = Model()
        self.cycle = 0
        self.seen: set[str] = set()

    async def step(self, i: Inputs, note: str = "") -> None:
        """Apply one cycle of inputs to both and compare the outputs after the edge."""
        _drive(self.dut, i)
        await Timer(1, unit="ns")
        before_hit = list(self.model.hit)
        evicting = i.fill and self.model.entries[self.model.victim] is not None
        if evicting and any(
            self.model.hit[p] and i.hold[p] and self.model.slot[p] == self.model.victim
            for p in range(2)
        ):
            self.seen.add("held copy outlives its entry")
        if i.fill and (i.clear or i.invalidate):
            self.seen.add("fill loses to a drop")
        if any(before_hit) and (i.clear or i.invalidate):
            self.seen.add("hit dropped")
        self.model.step(i)
        await _edge(self.dut)
        self.cycle += 1
        _check(self.dut, self.model, f"cycle {self.cycle} {note}")
        if any(self.model.hit):
            self.seen.add("hit")


@cocotb.test()
async def test_vec_page_reuse_directed(dut: Any) -> None:
    """The head's reuse cases, then random traffic, against the model."""
    b = Bench(dut)
    dut.i_clk.value = 0
    await b.step(Inputs(rst=1))
    await b.step(Inputs(rst=1))
    # Two fills, then a lookup on each page: both hit, from different entries.
    await b.step(Inputs(fill=1, fill_vpn=0x400, fill_ppn=0x83000))
    await b.step(Inputs(fill=1, fill_vpn=0x401, fill_ppn=0x83100))
    await b.step(Inputs(lookup=(1, 1), vpn=(0x400, 0x401)))
    assert int(dut.o_hit.value) == 0b11
    assert int(dut.o_ppn0.value) == 0x83000 and int(dut.o_ppn1.value) == 0x83100
    # Taking page 0's hit (entry 0, filled first) makes entry 1 the victim: the
    # next fill replaces 0x401 while page 1 holds its copy of 0x401's frame.
    await b.step(Inputs(hold=(1, 1), use=(1, 0)))
    await b.step(Inputs(hold=(0, 1), fill=1, fill_vpn=0x402, fill_ppn=0x83200))
    await b.step(Inputs(hold=(0, 1)))
    assert int(dut.o_hit.value) == 0b10 and int(dut.o_ppn1.value) == 0x83100
    await b.step(Inputs(lookup=(1, 1), vpn=(0x400, 0x401)))
    assert int(dut.o_hit.value) == 0b01, "0x400 was kept; 0x401 was replaced"
    # A different epoch matches nothing.
    await b.step(Inputs(epoch=1, lookup=(1, 1), vpn=(0x401, 0x402)))
    assert int(dut.o_hit.value) == 0
    # A fill and an invalidation in one cycle: the drop wins.
    await b.step(Inputs(lookup=(1, 0), vpn=(0x402, 0)))
    assert int(dut.o_hit.value) == 0b01
    await b.step(
        Inputs(hold=(1, 0), invalidate=1, fill=1, fill_vpn=0x403, fill_ppn=0x83300)
    )
    assert int(dut.o_hit.value) == 0
    await b.step(Inputs(lookup=(1, 1), vpn=(0x403, 0x402)))
    assert int(dut.o_hit.value) == 0
    # A clear drops a lookup in its own cycle.
    await b.step(Inputs(fill=1, fill_vpn=0x404, fill_ppn=0x83400))
    await b.step(Inputs(clear=1, lookup=(1, 1), vpn=(0x404, 0x404)))
    assert int(dut.o_hit.value) == 0
    # Random traffic over a few pages, frames and epochs.
    rng = random.Random(7)
    for n in range(6000):
        lookup = (int(rng.random() < 0.4), int(rng.random() < 0.4))
        i = Inputs(
            rst=int(rng.random() < 0.002),
            epoch=int(rng.random() < 0.15),
            clear=int(rng.random() < 0.03),
            invalidate=int(rng.random() < 0.03),
            fill=int(rng.random() < 0.3),
            fill_vpn=0x400 + rng.randrange(4),
            fill_ppn=rng.randrange(1 << 20),
            lookup=lookup,
            hold=(
                int(not lookup[0] and rng.random() < 0.6),
                int(not lookup[1] and rng.random() < 0.6),
            ),
            vpn=(0x400 + rng.randrange(4), 0x400 + rng.randrange(4)),
            use=(int(rng.random() < 0.3), int(rng.random() < 0.3)),
        )
        await b.step(i, f"random {n}")
    expected = {
        "hit",
        "held copy outlives its entry",
        "fill loses to a drop",
        "hit dropped",
    }
    assert expected <= b.seen, expected - b.seen
