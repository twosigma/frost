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

"""Check the L0 load cache against a direct-mapped Python model.

The model's index is the hashed one: bits [2:0] of the dword index take the
three lowest tag bits by XOR. FROST_TEST_L0_DEFER=1 models
STORE_DEFER: the store port registers a verdict (update, clear or nothing)
and applies it on the next edge, and a lookup misses on a pending store's
dword. The pre-index fixture supplies all four ports and enables DDR above
4 GiB. Check coherence queries from resident entries and deferred updates.
"""

import os
import random
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from config import RVY


def l0_index(address: int, depth: int) -> int:
    """Return the L0 index of a byte address (lq_l0_cache l0_index)."""
    index = (address // 8) % depth
    index ^= (address >> (3 + depth.bit_length() - 1)) & 7
    return index


def alias_for(index: int, color: int, depth: int) -> int:
    """Invert the hash for the requested index and low three tag bits."""
    return 0x8000_0000 + 8 * (depth * color + (index ^ color))


def drive_indices(dut: Any, depth: int, **addresses: int) -> None:
    """Drive precomputed inputs alongside each port whose address changes."""
    for port in ("lookup", "fill", "invalidate", "invalidate2"):
        if (address := addresses.get(port + "_addr")) is not None:
            getattr(dut, f"i_{port}_index_lo").value = l0_index(address, depth) & 7


WIDE = os.environ.get("FROST_TEST_L0_WIDE") == "1"
DEFER = os.environ.get("FROST_TEST_L0_DEFER") == "1"


def clear_inputs(dut: Any) -> None:
    """Set inactive addresses and strobes before the reset edge."""
    dut.i_rst_n.value = 0
    if RVY:
        dut.i_swap_block.value = 0
        dut.i_swap_addr.value = 0
    for name in (
        "i_lookup_cap",
        "i_query_line_addr",
        "i_lookup_index_lo",
        "i_fill_index_lo",
        "i_invalidate_index_lo",
        "i_invalidate2_index_lo",
        "i_lookup_addr",
        "i_fill_valid",
        "i_fill_write",
        "i_fill_kill",
        "i_fill_addr",
        "i_fill_data",
        "i_invalidate_valid",
        "i_invalidate_addr",
        "i_invalidate_block",
        "i_store_data",
        "i_store_strb",
        "i_invalidate2_valid",
        "i_invalidate2_addr",
        "i_lookup_invalidate_valid",
        "i_lookup_invalidate_addr",
        "i_lookup_invalidate_block",
        "i_invalidate_line_valid",
        "i_invalidate_line_addr",
        "i_flush_all",
    ):
        getattr(dut, name).value = 0


@cocotb.test()
async def test_capacity_and_coherence(dut: Any) -> None:
    """Fill and read back every index, clear each DMA line, then run random traffic."""
    depth = int(os.environ["FROST_TEST_L0_DEPTH"])
    rng = random.Random(0xCA_C4E)
    Clock(dut.i_clk, 10, unit="ns").start()
    entries: dict[int, tuple[int, int]] = {}
    # STORE_DEFER: the registered verdict (kind, index, dword, data, strobe).
    pending: list[tuple[str, int, int, int, int] | None] = [None]
    clear_inputs(dut)
    await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst_n.value = 1

    async def cycle(
        lookup: int,
        fill: tuple[int, int] | None = None,
        invalidates: tuple[int | None, int | None] = (None, None),
        suppress: int | None = None,
        line: int | None = None,
        flush: bool = False,
        store: tuple[int, int, int] | None = None,
        kill: bool = False,
        query: int | None = None,
    ) -> None:
        if store is not None:
            invalidates = (store[0], invalidates[1])
            suppress = store[0]
        dut.i_store_data.value = store[1] if store else 0
        dut.i_store_strb.value = store[2] if store else 0
        prior = entries.get(l0_index(store[0], depth)) if store else None
        update_store = (
            store is not None
            and store[2] != 0
            and (store[2] == 255 or (prior is not None and prior[0] == store[0] // 8))
        )
        drive_indices(
            dut,
            depth,
            lookup_addr=lookup,
            fill_addr=fill[0] if fill else 0,
            invalidate_addr=invalidates[0] or 0,
            invalidate2_addr=invalidates[1] or 0,
        )
        if query is None:
            query = lookup
        dut.i_query_line_addr.value = query
        dut.i_lookup_addr.value = lookup
        # A killed fill (a store or coherent cut that hits it this cycle)
        # presents its write but writes nothing.
        dut.i_fill_valid.value = fill is not None and not kill
        dut.i_fill_write.value = fill is not None
        dut.i_fill_kill.value = kill
        dut.i_fill_addr.value = fill[0] if fill else 0
        dut.i_fill_data.value = fill[1] if fill else 0
        for prefix, address in zip(("i_invalidate", "i_invalidate2"), invalidates):
            getattr(dut, prefix + "_valid").value = address is not None
            getattr(dut, prefix + "_addr").value = address or 0
        dut.i_lookup_invalidate_valid.value = suppress is not None
        dut.i_lookup_invalidate_addr.value = suppress or 0
        dut.i_invalidate_line_valid.value = line is not None
        dut.i_invalidate_line_addr.value = line or 0
        dut.i_flush_all.value = flush
        await Timer(1, unit="ns")
        saved = entries.get(l0_index(lookup, depth))
        hit = (lookup >> 30) != 1 and saved is not None and saved[0] == lookup // 8
        hit = hit and (suppress is None or suppress // 8 != lookup // 8)
        hit = hit and (
            line is None or l0_index(line, depth) // 4 != l0_index(lookup, depth) // 4
        )
        held = pending[0]
        group = l0_index(query, depth) & ~3
        present = any(i in entries for i in range(group, group + 4)) or (
            held is not None and held[0] == "update" and held[1] & ~3 == group
        )
        assert int(dut.o_query_line_valid.value) == present, (
            f"query {query:#x}, group={group}, pending={held}, expected {present}"
        )
        hit = hit and (held is None or held[2] != lookup // 8)
        assert bool(dut.o_lookup_hit.value) == hit, f"lookup {lookup:#x}, saved={saved}"
        if hit:
            assert saved is not None
            assert int(dut.o_lookup_data.value) == saved[1]
        await RisingEdge(dut.i_clk)
        if DEFER:
            defer_edge(fill, invalidates, line, flush, store, kill)
        elif flush:
            entries.clear()
        else:
            if update_store:
                assert store is not None
                mask = sum(
                    255 << (8 * lane) for lane in range(8) if store[2] & (1 << lane)
                )
                previous = (
                    prior[1] if prior is not None and prior[0] == store[0] // 8 else 0
                )
                entries[l0_index(store[0], depth)] = (
                    store[0] // 8,
                    (previous & ~mask) | (store[1] & mask),
                )
            elif fill and not kill:
                entries[l0_index(fill[0], depth)] = (fill[0] // 8, fill[1])
            for port, address in enumerate(invalidates):
                if port == 0 and update_store:
                    continue
                if address is not None:
                    index = l0_index(address, depth)
                    if index in entries and entries[index][0] == address // 8:
                        del entries[index]
            if line is not None:
                for index in list(entries):
                    if index // 4 == l0_index(line, depth) // 4:
                        del entries[index]
        await FallingEdge(dut.i_clk)

    def defer_edge(
        fill: tuple[int, int] | None,
        invalidates: tuple[int | None, int | None],
        line: int | None,
        flush: bool,
        store: tuple[int, int, int] | None,
        kill: bool,
    ) -> None:
        """Apply one clock edge of the STORE_DEFER cache to the model."""
        held = pending[0]
        updating = held is not None and held[0] == "update"
        clearing = held is not None and held[0] == "clear"
        fill_now = fill is not None and not kill and not updating
        verdict = None
        if invalidates[0] is not None and not flush:
            address = invalidates[0]
            strobe = store[2] if store else 0
            index, dword = l0_index(address, depth), address // 8
            line_same = line is not None and l0_index(line, depth) // 4 == index // 4
            inv2_same = (
                invalidates[1] is not None and l0_index(invalidates[1], depth) == index
            )
            fill_same = (
                fill_now and fill is not None and l0_index(fill[0], depth) == index
            )
            unknown = inv2_same or (
                fill_same and fill is not None and fill[0] // 8 == dword
            )
            if held is not None and updating and held[1] == index:
                known = held[2] == dword
            elif held is not None and clearing and held[1] == index:
                known = False
            else:
                known = index in entries and entries[index][0] == dword
            hit = not line_same and not unknown and not fill_same and known
            update = (
                not line_same
                and not inv2_same
                and (strobe == 255 or (strobe != 0 and hit))
            )
            if update:
                verdict = ("update", index, dword, store[1] if store else 0, strobe)
            elif unknown or hit:
                verdict = ("clear", index, dword, 0, 0)
        if flush:
            entries.clear()
        else:
            if held is not None and updating:
                _, index, dword, data, strobe = held
                mask = sum(
                    255 << (8 * lane) for lane in range(8) if strobe & (1 << lane)
                )
                prior = entries.get(index)
                assert strobe == 255 or (prior is not None and prior[0] == dword)
                previous = prior[1] if prior is not None and prior[0] == dword else 0
                entries[index] = (dword, (previous & ~mask) | (data & mask))
            elif fill_now and fill is not None:
                entries[l0_index(fill[0], depth)] = (fill[0] // 8, fill[1])
            if held is not None and clearing:
                _, index, dword, _, _ = held
                replaced = (
                    fill_now
                    and fill is not None
                    and l0_index(fill[0], depth) == index
                    and fill[0] // 8 != dword
                )
                if not replaced:
                    entries.pop(index, None)
            if invalidates[1] is not None:
                index = l0_index(invalidates[1], depth)
                if index in entries and entries[index][0] == invalidates[1] // 8:
                    del entries[index]
            if line is not None:
                for index in list(entries):
                    if index // 4 == l0_index(line, depth) // 4:
                        del entries[index]
        pending[0] = verdict

    # No two indexes may alias. At 256 entries this checks that address bit 10,
    # the top index bit, keeps the two halves apart.
    for index in range(depth):
        await cycle(
            0x8000_0000 + index * 8, (0x8000_0000 + index * 8, rng.getrandbits(64))
        )
    for index in range(depth):
        await cycle(0x8000_0000 + index * 8)
    # A DMA line invalidation clears all four dwords of the line, including the
    # top index group, and wins over a same-cycle fill into the line.
    for index in range(0, depth, 4):
        address = 0x8000_0000 + index * 8
        await cycle(address, (address + 24, rng.getrandbits(64)), line=address)
        for lane in range(4):
            await cycle(address + lane * 8)
    # All tag colors, with a known same-index alias and a distinct neighboring
    # group. In particular a cold pending allocation alone must answer a cut.
    for color in range(8):
        address = alias_for(0, color, depth)
        alias = alias_for(0, color ^ 4, depth)
        neighbor = alias_for(4, color ^ 1, depth)
        await cycle(address, flush=True)
        await cycle(neighbor, fill=(neighbor, 0x1234))
        await cycle(neighbor, store=(address, color + 1, 255), query=alias)
        await cycle(address, line=alias, query=alias)
        await cycle(address, query=alias)
        await cycle(neighbor, query=alias)
        await cycle(address, fill=(address, 0x9876))
        await cycle(address, query=alias)
        await cycle(alias, fill=(alias, color + 2))
        await cycle(address)
        await cycle(alias, query=neighbor)
    if WIDE:
        for low in (0x4000_0000, 0x8000_0000):
            upper = low | (1 << 32)
            await cycle(low, fill=(low, 0x1122))
            await cycle(upper)
            await cycle(upper, fill=(upper, 0x3344))
            await cycle(upper)
            await cycle(low)

    # Probe every merged value before it can be overwritten. The fill
    # competes for the port on the write edge, including in deferred mode.
    address = 0x80001000
    other = address + 8
    await cycle(other, fill=(other, 0xF00D))
    await cycle(address, store=(address, 0x0123456789ABCDEF, 255))
    if DEFER:
        await cycle(address)
    await cycle(address)
    for mask in range(1, 256):
        competing_fill = (other, rng.getrandbits(64))
        await cycle(
            address,
            None if DEFER else competing_fill,
            store=(address, rng.getrandbits(64), mask),
        )
        if DEFER:
            await cycle(address, competing_fill)
        await cycle(address)
        await cycle(other)

    # Consecutive partial stores must compose without an intervening fill.
    for mask in range(1, 255):
        await cycle(address, store=(address, rng.getrandbits(64), mask))
    if DEFER:
        await cycle(address)
    await cycle(address)

    # Cold partial writes must not allocate unknown bytes. AMO and DMA
    # invalidations still win over a store's cache update.
    await cycle(address, flush=True)
    await cycle(address, store=(address, 17, 1))
    await cycle(address)
    await cycle(address, invalidates=(None, address), store=(address, 22, 255))
    await cycle(address)
    await cycle(address, line=address, store=(address, 33, 255))
    await cycle(address)
    addresses = [
        base + index * 8
        for base in ([0, 0x4000_0000, 0x8000_0000] + ([0x1_4000_0000] if WIDE else []))
        for index in range(depth * 8)
    ]
    for _ in range(2500):
        address = rng.choice(addresses)
        index = l0_index(address, depth)
        other = rng.choice(
            (
                address,
                address ^ (depth * 8),
                rng.choice(addresses),
                alias_for(index, rng.randrange(8), depth),
                alias_for(index ^ 4, rng.randrange(8), depth),
            )
        )
        fill = (address, rng.getrandbits(64)) if rng.randrange(3) else None
        inv1 = other if rng.randrange(4) == 0 else None
        inv2 = address if rng.randrange(5) == 0 else None
        line = other if rng.randrange(6) == 0 else None
        await cycle(
            rng.choice((address, other)),
            fill,
            (inv1, inv2),
            inv1,
            line,
            flush=rng.randrange(100) == 0,
            store=(other, rng.getrandbits(64), rng.randrange(256))
            if rng.randrange(2)
            else None,
            kill=rng.randrange(8) == 0,
            query=rng.choice(addresses),
        )
        await cycle(address)
    # Back to back on four indexes and their aliases: stores, fills and
    # invalidations of one entry in consecutive cycles.
    near = [
        alias_for(index, color, depth) for index in (0, 1, 4, 5) for color in range(8)
    ]
    for _ in range(4000):
        address = rng.choice(near)
        other = rng.choice(near)
        inv2 = rng.choice(near) if rng.randrange(6) == 0 else None
        await cycle(
            rng.choice((address, other)),
            (rng.choice(near), rng.getrandbits(64)) if rng.randrange(2) else None,
            (None, inv2),
            None,
            rng.choice(near) if rng.randrange(10) == 0 else None,
            flush=rng.randrange(200) == 0,
            store=(
                address,
                rng.getrandbits(64),
                rng.choice((0, 255, rng.randrange(256))),
            )
            if rng.randrange(3)
            else None,
            kill=rng.randrange(8) == 0,
            query=rng.choice(addresses),
        )


@cocotb.test()
async def test_fill_collision_priorities(dut: Any) -> None:
    """Concurrent invalidations and store updates preserve the visible dword data."""
    depth = int(os.environ["FROST_TEST_L0_DEPTH"])

    async def step(**values: int) -> None:
        dut.i_clk.value = 0
        drive_indices(dut, depth, **values)
        for name, value in values.items():
            getattr(dut, "i_" + name).value = value
        await Timer(5, unit="ns")
        dut.i_clk.value = 1
        await Timer(5, unit="ns")

    clear_inputs(dut)
    await step(
        rst_n=0,
        lookup_addr=0,
        fill_valid=0,
        fill_write=0,
        fill_kill=0,
        fill_addr=0,
        fill_data=0,
        invalidate_valid=0,
        invalidate_addr=0,
        invalidate_block=0,
        store_data=0,
        store_strb=0,
        invalidate2_valid=0,
        invalidate2_addr=0,
        lookup_invalidate_valid=0,
        lookup_invalidate_addr=0,
        lookup_invalidate_block=0,
        invalidate_line_valid=0,
        invalidate_line_addr=0,
        flush_all=0,
    )
    await step(rst_n=1)
    address = 0x80002000
    for lane in range(4):
        await step(
            fill_valid=1, fill_write=1, fill_addr=address + 8 * lane, fill_data=lane + 1
        )
    # An alias has a different tag but the same four DMA invalidation indexes.
    await step(
        fill_addr=address + 24,
        fill_data=0xDEAD,
        invalidate_line_valid=1,
        invalidate_line_addr=address ^ (depth * 8),
    )
    for lane in range(4):
        await step(
            fill_valid=0,
            fill_write=0,
            invalidate_line_valid=0,
            lookup_addr=address + 8 * lane,
        )
        assert not int(dut.o_lookup_hit.value), "DMA alias left a dword valid"
    await step(
        fill_valid=1,
        fill_write=1,
        fill_addr=address,
        fill_data=0xBAD,
        invalidate2_valid=1,
        invalidate2_addr=address,
        lookup_addr=address,
    )
    await step(fill_valid=0, fill_write=0, invalidate2_valid=0)
    assert not int(dut.o_lookup_hit.value), "AMO invalidation lost to the fill"
    original = 0x0123456789ABCDEF
    await step(fill_valid=1, fill_write=1, fill_addr=address, fill_data=original)
    await step(fill_addr=address + 8, fill_data=0x11223344)
    if DEFER:
        # The deferred write owns the RAM port in the cycle after the launch.
        await step(
            fill_valid=0,
            fill_write=0,
            invalidate_valid=1,
            invalidate_addr=address,
            store_data=0xFEDCBA9876543210,
            store_strb=0xA5,
        )
        assert not int(dut.o_lookup_hit.value), "A pending store's dword must miss"
        await step(
            fill_valid=1,
            fill_write=1,
            fill_data=0xDEADBEEF,
            invalidate_valid=0,
            store_strb=0,
        )
    else:
        await step(
            fill_data=0xDEADBEEF,
            invalidate_valid=1,
            invalidate_addr=address,
            store_data=0xFEDCBA9876543210,
            store_strb=0xA5,
        )
    await step(fill_valid=0, fill_write=0, invalidate_valid=0, store_strb=0)
    assert int(dut.o_lookup_hit.value)
    mask = 0xFF00FF0000FF00FF
    assert int(dut.o_lookup_data.value) == (original & ~mask) | (
        0xFEDCBA9876543210 & mask
    )
    await step(lookup_addr=address + 8)
    assert int(dut.o_lookup_hit.value)
    assert int(dut.o_lookup_data.value) == 0x11223344, "displaced fill changed data"


@cocotb.test()
async def test_cbo_zero_block_invalidates_aliases_and_fills(dut: Any) -> None:
    """A block clear suppresses all eight hits and wins over an arriving fill."""
    depth = int(os.environ["FROST_TEST_L0_DEPTH"])

    async def settle(**values: int) -> None:
        drive_indices(dut, depth, **values)
        for name, value in values.items():
            getattr(dut, "i_" + name).value = value
        await Timer(1, unit="ns")

    async def tick(**values: int) -> None:
        await settle(clk=0, **values)
        await settle(clk=1)
        await settle(clk=0)

    clear_inputs(dut)
    await tick(rst_n=0)
    await tick(rst_n=1)
    base = 0x80000000
    block = base + (depth - 8) * 8
    # The invalidation uses a different tag at the same eight indexes. Its
    # tag-blind contract also prevents a coincident fill from recreating a hit.
    alias = block + depth * 8
    for lane in range(8):
        for index in range(depth):
            await tick(
                fill_valid=1,
                fill_write=1,
                fill_addr=base + index * 8,
                fill_data=index + 1,
            )
        await settle(
            lookup_addr=block + lane * 8,
            fill_addr=block + lane * 8,
            fill_data=0xBAD,
            invalidate_valid=1,
            invalidate_addr=alias,
            invalidate_block=1,
            lookup_invalidate_valid=1,
            lookup_invalidate_addr=alias,
            lookup_invalidate_block=1,
            store_strb=255,
        )
        assert not int(dut.o_lookup_hit.value), "A block clear must suppress a live hit"
        await tick()
        await settle(
            fill_valid=0,
            fill_write=0,
            invalidate_valid=0,
            invalidate_block=0,
            lookup_invalidate_valid=0,
            lookup_invalidate_block=0,
            store_strb=0,
        )
        for word in range(8):
            await settle(lookup_addr=block + word * 8)
            assert not int(dut.o_lookup_hit.value), f"Block word {word} survived"
        if depth > 8:
            await settle(lookup_addr=base)
            assert int(dut.o_lookup_hit.value), "The neighboring block must survive"
            assert int(dut.o_lookup_data.value) == 1

    if RVY:
        # An AMOSWAP.Y completion presents the swap address on port two.
        # The SQ port has a different, inactive address. Neither a fill
        # nor a deferred dword write may survive in the cleared block.
        for pending in (False, True) if DEFER else (False,):
            for lane in range(8):
                await tick(
                    fill_valid=1,
                    fill_write=1,
                    fill_addr=block + lane * 8,
                    fill_data=0x100 + lane,
                )
            if pending:
                await tick(
                    fill_valid=0,
                    fill_write=0,
                    invalidate_valid=1,
                    invalidate_addr=block + 8,
                    store_strb=255,
                    store_data=0x1234,
                )
            await tick(
                invalidate_valid=0,
                invalidate_addr=base,
                store_strb=0,
                invalidate2_valid=1,
                invalidate2_addr=block,
                swap_block=1,
                swap_addr=block,
                fill_valid=1,
                fill_write=1,
                fill_addr=block + 8,
                fill_data=0xBAD,
            )
            await tick(fill_valid=0, fill_write=0, invalidate2_valid=0, swap_block=0)
            for lane in range(8):
                await settle(lookup_addr=block + lane * 8)
                assert not int(dut.o_lookup_hit.value), (pending, lane)
            if depth > 8:
                await settle(lookup_addr=base)
                assert int(dut.o_lookup_hit.value)
                assert int(dut.o_lookup_data.value) == 1
