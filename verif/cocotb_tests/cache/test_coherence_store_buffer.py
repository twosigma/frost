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

from config import RVY

# Past this many records a scattered write waits while the head misses.
SHALLOW_RECORDS = 4
# Cycles without a head miss before scattered writes may use every record.
QUIET_CYCLES = 1024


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
        self.run = False
        self.quiet = QUIET_CYCLES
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
        head_miss: bool = False,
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
        if n + int(push) >= min(self.capacity, SHALLOW_RECORDS) and not claim:
            full = not push and len(records[-1].image) == 32
            ready = ready and (full or self.run or self.quiet >= QUIET_CYCLES)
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
            i_head_miss=int(head_miss),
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
        self.quiet = 0 if head_miss else self.quiet + 1
        if push and not merge and records:
            previous = records[-1].address
            step = ((addr >> 6) - (previous >> 6)) % 64
            self.run = step <= 1 and addr >> 12 == previous >> 12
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
            head_miss=cycle in (100, 1800),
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


@cocotb.test()
async def scattered_records_wait_after_a_head_miss(dut: Any) -> None:
    """Require 1,024 consecutive quiet cycles before a fifth scattered store."""
    b = Buffer(dut)
    await b.reset()
    for i in range(SHALLOW_RECORDS):
        await b.step(0x1000 * (i + 1), i, head_miss=i > 0)
    for _ in range(17):
        await b.step()
        assert not b.credit
    # Restart the interval. Credit is sampled before each edge.
    await b.step(head_miss=True)
    for _ in range(QUIET_CYCLES):
        await b.step()
        assert not b.credit
    await b.step()
    for i in range(SHALLOW_RECORDS, b.capacity):
        await b.step(0x1000 * (i + 1), i)
    assert len(b.records) == b.capacity and not b.credit
    await b.drain()


@cocotb.test()
async def partial_run_stays_in_one_page(dut: Any) -> None:
    """Check the line step of a partial fourth record at the page boundary."""
    for fourth, continues in (
        (0x1FE0, True),  # Same line.
        (0x1000, True),  # Six-bit line index wraps in this page.
        (0x2000, False),  # Physically adjacent but in the next page.
        (0x1F80, False),  # Backwards by one line.
    ):
        b = Buffer(dut)
        await b.reset()
        for addr in (0x1200, 0x1400, 0x1FC0, fourth):
            await b.step(addr, addr, head_miss=b.accepted > 0)
        assert not b.credit  # The incoming address cannot supply credit.
        await b.step()
        assert b.credit == continues
        await b.drain()


@cocotb.test()
async def claim_and_full_sector_restore_credit(dut: Any) -> None:
    """Combine at the limit, then follow a full sector even without a run."""
    b = Buffer(dut)
    await b.reset()
    for i in range(1, 5):
        await b.step(i * 0x1000, i, head_miss=i > 1)
    assert not b.credit
    await b.step(claim=True)
    for offset in (8, 16, 24):
        await b.step(0x4000 + offset, offset, claim=offset < 24)
    # The final mask becomes visible only after the write.
    assert not b.credit
    await b.step()
    await b.step(0x5000, 5, seal=0)
    assert len(b.records) == 5 and not b.credit
    await b.step(pop=True, seal=1)
    await b.step()
    assert not b.credit
    await b.step(pop=True)
    assert not b.credit  # No speculative credit from the simultaneous pop.
    await b.step()
    await b.step(0x6000, 6)
    await b.drain()


@cocotb.test()
async def streaming_sectors_use_all_records_during_a_miss(dut: Any) -> None:
    """Fill eight records with write/memset_sd, partial48 and cbo.zero bursts."""
    for size in (64, 48, 0):
        b = Buffer(dut)
        await b.reset()
        for line in range(4):
            base = 0x80001000 + 64 * line
            if size == 0:
                await b.step(base, zero=True, head_miss=line > 0)
                await b.step(head_miss=True)  # Allocate the upper twin.
                assert not b.credit
                await b.step(head_miss=True)
            else:
                for offset in range(0, size, 8):
                    if line == 3 and offset == 32:
                        # At seven records the preceding write reserved the
                        # last slot. Its merge frees that credit one cycle later.
                        assert not b.credit
                        await b.step(head_miss=True)
                    claim = offset + 8 < size and (offset + 8) % 32 != 0
                    await b.step(
                        base + offset,
                        base ^ offset,
                        claim=claim,
                        head_miss=b.accepted > 0,
                    )
        assert len(b.records) == b.capacity == 8 and not b.credit
        await b.drain()


@cocotb.test()
async def reset_discards_miss_and_pending_twin(dut: Any) -> None:
    """Clear the miss history and cancel an unacknowledged zero on reset."""
    b = Buffer(dut)
    await b.reset()
    for i in range(1, 4):
        await b.step(0x1000 * i, i, head_miss=i > 1)
    await b.step(0x4000, zero=True, head_miss=True)
    assert b.twin and not b.credit
    b = Buffer(dut)
    await b.reset()
    for i in range(b.capacity):
        await b.step(0x1000 * (i + 1), 100 + i)
    assert len(b.records) == b.capacity and not b.credit
    await b.drain()


if RVY:

    @cocotb.test()
    @cocotb.parametrize(set_tag=(False, True))
    async def tag_change_on_promotion(dut: Any, set_tag: bool) -> None:
        """Merge into the younger record as the old head retires."""
        b = Buffer(dut)
        await b.reset()
        base = 0x8000_0000
        dut.i_push.value = 1
        dut.i_addr.value = base
        dut.i_mask.value = 0xFF
        await b.clock()
        # The younger record has independent tags and four distinct dwords.
        dut.i_seal.value = 1
        dut.i_seal_index.value = 0
        dut.i_cap.value = dut.i_ctag.value = 1
        dut.i_addr.value = base + 64
        dut.i_data.value, dut.i_data_hi.value = 0x11, 0x22
        await b.clock()
        dut.i_seal.value = 0
        dut.i_addr.value = base + 80
        dut.i_ctag.value = int(not set_tag)
        dut.i_data.value, dut.i_data_hi.value = 0x33, 0x44
        await b.clock()
        assert b.get("o_count") == 2 and b.get("o_next") == 2
        assert b.get("o_ctag") == (1 if set_tag else 3) << 2

        # On the pop edge, either replace the upper capability or clear
        # its tag with one byte of the most significant dword.
        dut.i_pop.value = 1
        dut.i_addr.value = base + (80 if set_tag else 88)
        dut.i_cap.value = int(set_tag)
        dut.i_ctag.value = 1
        dut.i_data.value, dut.i_data_hi.value = 0xABCD, 0x5678
        dut.i_mask.value = 0x02
        await Timer(1, unit="ns")
        assert b.get("o_combined")
        await b.clock()
        dut.i_push.value = dut.i_pop.value = 0
        low, high = (0xABCD, 0x5678) if set_tag else (0x33, 0xAB44)
        expected = 0x11 | (0x22 << 64) | (low << 128) | (high << 192)
        # Check both immediate head forwarding and the committed RAM image.
        for _ in range(2):
            assert b.get("o_head") == 1 and b.get("o_count") == 1
            assert b.get("o_ctag") == (3 if set_tag else 1) << 2
            assert b.get("o_head_mask") == 0xFFFF_FFFF
            assert b.get("o_head_data") == expected
            await b.clock()

    @cocotb.test()
    async def records_hold_capability_tags_by_the_clearing_rule(dut: Any) -> None:
        """Merge capability and scalar writes into records and check their tags.

        A reference keeps, for each record, the bytes, mask and one tag for
        each 16-byte granule: a capability store sets its granule's tag from
        its tag input, any other write to a byte of a granule clears it, and
        a write elsewhere leaves it. A cbo.zero record and its twin hold none.
        """
        rng = random.Random(0x5C7A)

        async def step(**values: int) -> None:
            for name, value in values.items():
                getattr(dut, name).value = value
            dut.i_clk.value = 0
            await Timer(1, unit="ns")
            dut.i_clk.value = 1
            await Timer(1, unit="ns")
            dut.i_clk.value = 0
            await Timer(1, unit="ns")

        def get(name: str) -> int:
            return int(getattr(dut, name).value)

        for signal in dut:
            if signal._name.startswith("i_"):
                signal.value = 0
        await step(i_rst=1)
        await step(i_rst=0)
        base = 0x8000_0000
        records = len(dut.o_valid)
        seen = {"set": 0, "cleared": 0, "kept": 0}
        slot = 0
        for record in range(40):
            sector = base + 64 * record
            data = bytearray(32)
            mask = 0
            ctag = 0
            for _ in range(rng.randrange(1, 12)):
                assert get("o_ready")
                before = ctag
                if rng.randrange(2):
                    granule = rng.randrange(2)
                    low, high, tag = (
                        rng.getrandbits(64),
                        rng.getrandbits(64),
                        rng.randrange(4) != 0,
                    )
                    await step(
                        i_push=1,
                        i_addr=sector + 16 * granule,
                        i_data=low,
                        i_data_hi=high,
                        i_mask=0xFF,
                        i_cap=1,
                        i_ctag=int(tag),
                    )
                    data[16 * granule : 16 * granule + 16] = (
                        low | (high << 64)
                    ).to_bytes(16, "little")
                    mask |= 0xFFFF << (16 * granule)
                    ctag = (ctag & ~(1 << granule)) | (int(tag) << granule)
                    seen["set"] += int(tag)
                else:
                    dword = rng.randrange(4)
                    value, strobes = rng.getrandbits(64), rng.randrange(1, 256)
                    await step(
                        i_push=1,
                        i_addr=sector + 8 * dword,
                        i_data=value,
                        i_data_hi=rng.getrandbits(64),
                        i_mask=strobes,
                        i_cap=0,
                        i_ctag=1,
                    )
                    for byte in range(8):
                        if strobes & (1 << byte):
                            data[8 * dword + byte] = (value >> (8 * byte)) & 255
                    mask |= strobes << (8 * dword)
                    ctag &= ~(1 << (dword // 2))
                    seen["cleared"] += int(before != ctag)
                    seen["kept"] += int(before == ctag and before != 0)
                await step(i_push=0, i_cap=0, i_ctag=0)
                # The record is the only one held, so it is the head.
                assert get("o_head") == slot
                assert (get("o_ctag") >> (2 * slot)) & 3 == ctag
                assert get("o_head_mask") == mask
                stored = get("o_head_data")
                for byte in range(32):
                    if mask & (1 << byte):
                        assert (stored >> (8 * byte)) & 255 == data[byte]
                # A set tag has every byte of its granule masked.
                for granule in range(2):
                    if ctag & (1 << granule):
                        assert (mask >> (16 * granule)) & 0xFFFF == 0xFFFF
            await step(i_seal=1, i_seal_index=slot)
            await step(i_seal=0, i_pop=1)
            await step(i_pop=0)
            slot = (slot + 1) % records
        assert seen["set"] > 20 and seen["cleared"] > 10 and seen["kept"] > 10
        # A cbo.zero record and its twin hold no tag, whatever i_ctag is.
        await step(i_push=1, i_addr=base, i_zero=1, i_ctag=1, i_cap=0)
        await step(i_push=0, i_zero=0, i_ctag=0)
        await step()
        assert get("o_zero") == get("o_valid") != 0
        assert (
            get("o_ctag")
            & sum(3 << (2 * s) for s in range(records) if (get("o_valid") >> s) & 1)
            == 0
        )
