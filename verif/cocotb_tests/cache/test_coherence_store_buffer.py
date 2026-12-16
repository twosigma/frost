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

"""Compare sector records with an ordered scalar-store reference."""

from dataclasses import dataclass, field
import random
from typing import Any

import cocotb
from cocotb.triggers import Timer


@dataclass
class Record:
    """Represent one physical allocation by its accepted contributors."""

    address: int
    tag: int
    zero: bool = False
    twin: bool = False
    sealed: bool = False
    endpoint: int | None = None
    contributors: int = 0
    image: dict[int, int] = field(default_factory=dict)


class Buffer:
    """Predict slots, byte images, credits and delayed acknowledgements."""

    def __init__(self, dut: Any) -> None:
        """Start with no previous launch credit."""
        self.dut = dut
        self.capacity = len(dut.o_valid)
        self.records: list[Record] = []
        self.head = self.accepted = self.retired = self.acks = 0
        self.credit = False
        self.twin: Record | None = None
        self.claim: int | None = None

    def get(self, name: str) -> int:
        """Sample a settled port."""
        return int(getattr(self.dut, name).value)

    async def reset(self) -> None:
        """Initialize every input and sample the first free credit."""
        for signal in self.dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        self.dut.i_rst.value = 1
        await self.clock()
        self.dut.i_rst.value = 0
        await self.step()

    async def clock(self) -> None:
        """Advance one settled edge."""
        await Timer(1, unit="ns")
        self.dut.i_clk.value = 1
        await Timer(1, unit="ns")
        self.dut.i_clk.value = 0
        await Timer(1, unit="ns")

    async def check(self) -> None:
        """Check every live record and the payload at the head."""
        assert self.get("o_count") == len(self.records)
        assert self.get("o_head") == self.head
        assert self.get("o_valid") == sum(
            1 << ((self.head + age) % self.capacity) for age in range(len(self.records))
        )
        assert (
            sum(r.contributors for r in self.records)
            == self.accepted - self.retired
            <= self.capacity * 32
        )
        assert self.get("o_twin_pending") == (self.twin is not None)
        assert self.get("o_twin_alloc") == (
            self.twin is not None and len(self.records) < self.capacity
        )
        if self.twin:
            assert self.get("o_twin_addr") == self.twin.address
            assert (
                self.get("o_twin_index")
                == (self.head + len(self.records)) % self.capacity
            )
        for age, r in enumerate(self.records):
            slot = (self.head + age) % self.capacity
            upper = bool(
                age
                and r.address & 32
                and self.records[age - 1].address == r.address - 32
            )
            for name, width, expected in (
                ("sealed", 1, r.sealed),
                ("acquired", 1, r.endpoint is not None),
                ("ep", 3, r.endpoint or 0),
                ("addr", 32, r.address),
                ("contributors", 6, r.contributors),
                ("zero", 1, r.zero),
                ("twin", 1, r.twin),
                ("full", 1, len(r.image) == 32),
                (
                    "block_word_mask",
                    8,
                    sum(1 << word for word in {b // 4 for b in r.image}),
                ),
                ("upper", 1, upper),
            ):
                actual = (self.get(f"o_{name}") >> (slot * width)) & ((1 << width) - 1)
                assert actual == expected, (slot, name, actual, expected, r)
            self.dut.i_read_index.value = slot
            await Timer(1, unit="ns")
            mask = sum(1 << byte for byte in r.image)
            assert self.get("o_read_mask") == mask
            # Payload RAM exposes data and tag only at the head. Draining
            # every test checks these fields for every allocated record.
            if age == 0:
                assert self.get("o_head_mask") == mask
                assert self.get("o_head_tag") == r.tag
                data = self.get("o_head_data")
                for byte, value in r.image.items():
                    assert data >> (8 * byte) & 255 == value

    async def step(
        self,
        address: int | None = None,
        data: int = 0,
        mask: int = 255,
        *,
        zero: bool = False,
        claim: bool = False,
        pop: bool = False,
        seal: int | None = None,
        acquire: int | None = None,
        ep: int = 0,
        pair: bool = False,
    ) -> None:
        """Drive one cycle. Indices are ages before this edge's head pop."""
        records = self.records
        n = len(records)
        push = address is not None
        addr = address or 0
        tag = self.accepted % 128
        if push:
            assert self.credit and self.twin is None and mask
            if self.claim is not None:
                assert not zero and addr & -32 == self.claim
        assert not pop or (records[0].sealed and (not self.twin or n > 1))
        assert not pair or acquire is not None
        merge = bool(
            push
            and not zero
            and n
            and not records[-1].sealed
            and records[-1].address == addr & -32
        )
        allocate_twin = bool(self.twin and n < self.capacity)
        # Reserve an arriving pulse without borrowing this edge's pop. A
        # claim on the last allocation reserves it. At capacity we need room for
        # two more contributors in the youngest unsealed, partial sector.
        ready = not self.twin and not zero and n + int(push) < self.capacity
        if claim and not self.twin and not zero:
            if n == self.capacity - 1 and push:
                ready = True
            elif n == self.capacity:
                last = records[-1]
                ready = (
                    not last.sealed and len(last.image) < 32 and last.contributors < 30
                )
        values = dict(
            i_push=int(push),
            i_addr=addr,
            i_mask=mask,
            i_data=data,
            i_tag=tag,
            i_zero=int(zero),
            i_merge_claim=int(claim),
            i_pop=int(pop),
            i_seal=int(seal is not None),
            i_seal_index=(self.head + (seal or 0)) % self.capacity,
            i_acquire=int(acquire is not None),
            i_acquire_index=(self.head + (acquire or 0)) % self.capacity,
            i_acquire_ep=ep,
            i_acquire_pair=int(pair),
        )
        for name, value in values.items():
            getattr(self.dut, name).value = value
        await Timer(1, unit="ns")
        assert self.get("o_ready") == ready
        assert self.get("o_combined") == merge
        if records:
            for other in (records[-1].address, records[-1].address ^ 32, addr):
                self.dut.i_addr.value = other
                await Timer(1, unit="ns")
                assert self.get("o_ready") == ready
        self.credit = ready
        if push:
            self.accepted += 1
            if zero:
                block = addr & -64
                records.append(
                    Record(
                        block,
                        tag,
                        zero=True,
                        sealed=True,
                        contributors=1,
                        image=dict.fromkeys(range(32), 0),
                    )
                )
                self.twin = Record(
                    block + 32,
                    tag,
                    zero=True,
                    twin=True,
                    sealed=True,
                    image=dict.fromkeys(range(32), 0),
                )
            else:
                if not merge:
                    records.append(Record(addr & -32, tag))
                record = records[-1]
                record.contributors += 1
                for byte in range(8):
                    if mask >> byte & 1:
                        record.image[(addr & 24) + byte] = data >> (8 * byte) & 255
                if record.contributors == 32:
                    record.sealed = True
        if allocate_twin:
            assert self.twin is not None
            records.append(self.twin)
            self.twin = None
        self.claim = records[-1].address if claim else None
        if seal is not None:
            assert int(pop) <= seal < n
            records[seal].sealed = True
        if acquire is not None:
            assert int(pop) <= acquire < n and records[acquire].endpoint is None
            records[acquire].endpoint = ep
            if pair:
                lower, upper = records[acquire : acquire + 2]
                assert lower.address % 64 == 0 and upper.address == lower.address + 32
                assert len(lower.image) == len(upper.image) == 32
                assert upper.endpoint is None and not lower.zero and not upper.zero
                upper.twin = upper.sealed = True
        if pop:
            self.retired += records.pop(0).contributors
            self.head = (self.head + 1) % self.capacity
        await self.clock()
        done = (push and not zero) or allocate_twin
        assert self.get("o_done") == done
        self.acks += done
        await self.check()

    async def drain(self) -> None:
        """Install all remaining records, counting a zero pair exactly once."""
        while self.records or self.twin:
            if self.twin and len(self.records) < self.capacity:
                await self.step()
            elif not self.records[0].sealed:
                await self.step(seal=0)
            else:
                await self.step(pop=True, seal=1 if len(self.records) > 1 else None)
        await self.step()
        assert self.accepted == self.retired == self.acks


async def random_records(dut: Any, arbitrary: bool) -> None:
    """Exercise partial masks, contributor limits, sealing and circular reuse."""
    b = Buffer(dut)
    await b.reset()
    rng = random.Random(7316)
    records = b.records
    for cycle in range(3000):
        push = b.credit and (cycle < 100 or rng.randrange(4) != 0)
        addr = (
            0x80000000
            + (0 if cycle < 100 else rng.randrange(b.capacity + 1) * 32)
            + rng.randrange(4) * 8
        )
        data = rng.getrandbits(64)
        mask = rng.randrange(1, 256)
        pop = bool(records and records[0].sealed and rng.randrange(3) == 0)
        seal = None
        if records and cycle >= 100:
            age = rng.randrange(len(records)) if arbitrary else int(pop)
            if rng.randrange(3) == 0 and int(pop) <= age < len(records):
                seal = age
        acquire = rng.randrange(len(records)) if records else None
        if acquire is not None and (
            records[acquire].endpoint is not None or (pop and acquire == 0)
        ):
            acquire = None
        await b.step(
            addr if push else None,
            data,
            mask,
            pop=pop,
            seal=seal,
            acquire=acquire,
            ep=cycle % 8,
        )
    assert b.accepted > 500 and b.retired > 400
    await b.drain()


@cocotb.test()
async def records_preserve_scalar_bytes_and_credit(dut: Any) -> None:
    """Seal the head or its successor on pop, as the L1D does."""
    await random_records(dut, arbitrary=False)


@cocotb.test()
async def arbitrary_seal_robustness(dut: Any) -> None:
    """Exercise arbitrary live seal indices outside the production selection rule."""
    await random_records(dut, arbitrary=True)


@cocotb.test()
async def zero_waits_for_twin_credit(dut: Any) -> None:
    """Fill the last record with a zero and delay its ack through a pop."""
    b = Buffer(dut)
    await b.reset()
    for i in range(b.capacity - 1):
        await b.step(64 * i, 42 + i)
    await b.step(0x100, zero=True, seal=0)
    await b.step()
    await b.step(pop=True, seal=1)
    await b.step()
    await b.drain()


@cocotb.test()
async def acquire_data_pair(dut: Any) -> None:
    """Build a full pair across wrap and acquire the lower half on endpoint six."""
    b = Buffer(dut)
    await b.reset()
    for i in range(b.capacity - 1):
        await b.step(i * 64, 123)
    await b.drain()
    for offset in range(0, 64, 8):
        await b.step(0x100 + offset, 0x1122334455667788 + offset)
    await b.step(seal=0, acquire=0, pair=True, ep=6)
    await b.drain()


@cocotb.test()
async def persistent_claim_at_capacity(dut: Any) -> None:
    """Hold credit through gaps, merge at capacity, and stop at the contributor guard."""
    b = Buffer(dut)
    await b.reset()
    for i in range(b.capacity - 1):
        await b.step(i * 64, i)
    await b.step(0x100, 42, claim=True)
    for _ in range(4):
        await b.step(claim=True)
    for i in range(30):
        await b.step(0x108, i, claim=True)
    assert not b.credit
    await b.step(claim=True)
    await b.drain()
