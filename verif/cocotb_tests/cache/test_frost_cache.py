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

"""Test tagged line transactions through frost_cache_test_harness.

The topology matches CPU integration:
frost_cache_hierarchy -> line_port_axi_bridge -> axi_behavioral_memory.
Ports up, iup, and wup serve data, instructions, and page-table walks.
Reads are checked against a byte-granular model and responses must echo
request ids. Small caches (L1 1 KiB, L2 4 KiB) force evictions. The registry
also runs with SIM_FAST_MAINT=1 and out-of-order responses (MEM_REORDER=1),
and with direct-mapped caches (L1D_WAYS=L1I_WAYS=L2_WAYS=1).

Tests read the cache geometry from the harness parameters (CacheGeometry)
and push lines out with reads of never-touched lines of the same set
(evict_l1d, evict_l2), so they hold for any number of ways.
"""

import itertools

import random
from dataclasses import dataclass
from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge, Timer

from cocotb_tests.axi.write_responses import WriteEdge, check_single_write

CLOCK_PERIOD_NS = 10
LINE_BYTES = 32
BASE_ADDR = 0x8000_0000

# Address window for the randomized tests: 1024 lines = 32 KiB, comfortably
# larger than L1 (1 KiB) and L2 (4 KiB) so both levels evict constantly.
WINDOW_LINES = 1024

# Per-test regions 256 KiB apart; tests that share a region use different
# lines. The behavioral DDR persists across the in-run resets between cocotb
# tests (like real DDR). Each reference starts from untouched backing memory.
SMOKE_BASE = BASE_ADDR + 0x00000
PARTIAL_BASE = BASE_ADDR + 0x40000
EVICT_BASE = BASE_ADDR + 0x80000
STROBE_BASE = BASE_ADDR + 0xC0000
THRASH_BASE = BASE_ADDR + 0x100000
RANDOM_BASE = BASE_ADDR + 0x140000
IFETCH_BASE = BASE_ADDR + 0x180000
ISTALE_BASE = BASE_ADDR + 0x1C0000
MIXED_BASE = BASE_ADDR + 0x200000
FENCE_BASE = BASE_ADDR + 0x240000
FENCE2_BASE = BASE_ADDR + 0x280000
PERF_BASE = BASE_ADDR + 0x2C0000
OVERLAP_BASE = BASE_ADDR + 0x300000
WALK_BASE = BASE_ADDR + 0x340000
WALK2_BASE = BASE_ADDR + 0x380000
WALK3_BASE = BASE_ADDR + 0x3C0000
LATENCY_BASE = BASE_ADDR + 0xD80000
RESPONSE_BASE = BASE_ADDR + 0xDC0000

# Eviction aliases (see evict_l1d and evict_l2): lines that are only ever
# read, each at most once per run, in the top MiB of the harness's memory,
# above every bench's regions.
ALIAS_BASE = BASE_ADDR + 0xF00000
ALIAS_BYTES = 0x100000

RESP_TIMEOUT_CYCLES = 20_000
# An L1 read hit's response is sampled on the third rising edge after the
# request's: the tag read, the decision with every way's data read, and the
# data register after the block RAMs.
L1_READ_HIT_CYCLES = 3
SWEEP_TIMEOUT_CYCLES = 200_000

# The harness's up/iup/dma ports carry UP_ID_BITS=3 ids and the walker port
# UP_ID_BITS-1 (the walker/L1I arbiter prefixes one bit); each port's driver
# cycles through its id space so consecutive transactions never share one.
UP_ID_BITS = 3
_port_ids = {
    "up": itertools.cycle(range(1 << UP_ID_BITS)),
    "iup": itertools.cycle(range(1 << UP_ID_BITS)),
    "wup": itertools.cycle(range(1 << (UP_ID_BITS - 1))),
    "dma": itertools.cycle(range(1 << UP_ID_BITS)),
}

# Packed cache_instance_perf_events_t layout, MSB first: the demand and
# prefetch refills, two combining events, two L1D hit-path events, access,
# hit, miss, writeback (1 bit each), the MissOutstandingBits-wide outstanding
# count, then hit_under_miss, slot_full_stall, conflict_stall (1 bit each).
PERF_FIELD_WIDTHS = {
    "fill": 1,
    "fill_prefetch": 1,
    "store_combined": 1,
    "store_combined_under_miss": 1,
    "path_hit": 1,
    "path_hit_under_miss": 1,
    "access": 1,
    "hit": 1,
    "miss": 1,
    "writeback": 1,
    "miss_outstanding": 5,
    "hit_under_miss": 1,
    "slot_full_stall": 1,
    "conflict_stall": 1,
}
# Packed cache_write_perf_events_t layout, MSB first. Service observations
# precede the original write-cost fields.
PERF_WRITE_FIELD_WIDTHS = {
    "wb_sent": 5,
    "wb_valid": 5,
    "wb_frozen": 5,
    "wb_alloc": 1,
    "prefetch_declined_wb": 1,
    "prefetch_pause": 1,
    "dma_accepted": 1,
    "write_fill": 1,
    "write_fill_outstanding": 5,
    "write_read_wait": 1,
    "write_read_waiting": 1,
}
PERF_INSTANCE_WIDTH = sum(PERF_FIELD_WIDTHS.values())
PERF_WRITE_WIDTH = sum(PERF_WRITE_FIELD_WIDTHS.values())
# cache_hierarchy_perf_events_t, MSB first: the l1i, l1d, and l2 instance
# bundles, then the L2's write costs (l2_write). Each bundle's least
# significant bit and its fields, MSB first.
PERF_BUNDLES = {
    "l1i": (PERF_WRITE_WIDTH + 2 * PERF_INSTANCE_WIDTH, PERF_FIELD_WIDTHS),
    "l1d": (PERF_WRITE_WIDTH + PERF_INSTANCE_WIDTH, PERF_FIELD_WIDTHS),
    "l2": (PERF_WRITE_WIDTH, PERF_FIELD_WIDTHS),
    "l2_write": (0, PERF_WRITE_FIELD_WIDTHS),
}


def _clear_inputs(dut: Any) -> None:
    dut.i_up_req_valid.value = 0
    dut.i_up_req_write.value = 0
    dut.i_up_req_addr.value = 0
    dut.i_up_req_wdata.value = 0
    dut.i_up_req_wstrb.value = 0
    dut.i_up_req_id.value = 0
    dut.i_iup_req_valid.value = 0
    dut.i_iup_req_write.value = 0
    dut.i_iup_req_addr.value = 0
    dut.i_iup_req_wdata.value = 0
    dut.i_iup_req_wstrb.value = 0
    dut.i_iup_req_id.value = 0
    dut.i_wup_req_valid.value = 0
    dut.i_wup_req_write.value = 0
    dut.i_wup_req_addr.value = 0
    dut.i_wup_req_wdata.value = 0
    dut.i_wup_req_wstrb.value = 0
    dut.i_wup_req_id.value = 0
    dut.i_dma_req_valid.value = 0
    dut.i_dma_req_write.value = 0
    dut.i_dma_req_addr.value = 0
    dut.i_dma_req_wdata.value = 0
    dut.i_dma_req_wstrb.value = 0
    dut.i_dma_req_id.value = 0
    dut.i_coh_admit_ready.value = 0
    dut.i_coh_inval_done.value = 0
    dut.i_fence_sync.value = 0
    dut.i_down_hold.value = 0
    dut.i_down_response_error.value = 0


def l2_line_bytes(dut: Any) -> int:
    """Return the harness's L2 line size, a multiple of LINE_BYTES."""
    return int(dut.L2_LINE_BYTES.value)


def _l2_sweeping(dut: Any) -> bool:
    """Report whether the L2's reset tag sweep still refuses requests.

    No upstream ready reflects the L2 (the walker sequencer answers ready
    itself), so the bench reads the L2's maintenance state directly.
    """
    return int(dut.cache_hierarchy.cluster_cache.l2_cache.o_maint_busy.value) == 1


@dataclass(frozen=True)
class CacheGeometry:
    """The harness's cache sizes and ways, read from its parameters."""

    l1d_bytes: int
    l1d_ways: int
    l1i_bytes: int
    l1i_ways: int
    l2_bytes: int
    l2_ways: int
    l2_line: int

    @property
    def l1d_way_bytes(self) -> int:
        """Return the bytes per L1D way: lines this far apart share a set."""
        return self.l1d_bytes // self.l1d_ways

    @property
    def l2_way_bytes(self) -> int:
        """Return the bytes per L2 way: lines this far apart share a set."""
        return self.l2_bytes // self.l2_ways

    def l1d_set(self, addr: int) -> int:
        """Return addr's L1D set."""
        return (addr % self.l1d_way_bytes) // LINE_BYTES

    def l2_set(self, addr: int) -> int:
        """Return addr's L2 set."""
        return (addr % self.l2_way_bytes) // self.l2_line

    @staticmethod
    def evicting_misses(ways: int) -> int:
        """Return how many new lines of a set, each read twice, evict any line of it.

        The first ways - 1 lines may take invalid ways. A fill touches the
        pseudo-LRU state only one time in 32 (bimodal insertion), but each
        line's second read hits and makes it the set's most recently used, so
        after that the tree pseudo-LRU replaces every way within `ways` lines.
        """
        return 2 * ways - 1


def cache_geometry(dut: Any) -> CacheGeometry:
    """Return the harness's cache geometry."""
    return CacheGeometry(
        l1d_bytes=int(dut.L1_CACHE_BYTES.value),
        l1d_ways=int(dut.L1D_WAYS.value),
        l1i_bytes=int(dut.L1I_CACHE_BYTES.value),
        l1i_ways=int(dut.L1I_WAYS.value),
        l2_bytes=int(dut.L2_CACHE_BYTES.value),
        l2_ways=int(dut.L2_WAYS.value),
        l2_line=int(dut.L2_LINE_BYTES.value),
    )


# Alias lines handed out since the last reset; a reset empties every cache,
# so they are new again afterwards.
_aliases_used: set[int] = set()


def fresh_aliases(addr: int, stride: int, count: int, avoid: Any = None) -> list[int]:
    """Return count unused alias lines congruent to addr's line modulo stride.

    The lines lie in the alias region and have never been read since the
    last reset, so every cache misses on them. avoid(alias), if given,
    excludes candidates.
    """
    offset = (addr % stride) & ~(LINE_BYTES - 1)
    out: list[int] = []
    n = 0
    while len(out) < count:
        cand = ALIAS_BASE + n * stride + offset
        n += 1
        assert cand < ALIAS_BASE + ALIAS_BYTES, "the eviction alias region is used up"
        if cand in _aliases_used or (avoid is not None and avoid(cand)):
            continue
        _aliases_used.add(cand)
        out.append(cand)
    return out


def _reader(dut: Any, port: str, read: Any) -> Any:
    """Return read, or a coroutine function reading a line on port."""
    if read is not None:
        return read

    async def _read(addr: int) -> int:
        return await _port_transaction(dut, port, write=False, addr=addr)

    return _read


async def evict_l1d(
    dut: Any,
    addr: int,
    avoid_l2_sets: frozenset[int] = frozenset(),
    read: Any = None,
) -> list[int]:
    """Push addr's line out of the L1D with reads of new lines of its set.

    Each line is read twice, so that it becomes the set's most recently used
    (see evicting_misses). A dirty copy is written back to the L2. The reads
    lie in other L2 sets than addr's and avoid_l2_sets, so the L2 keeps what
    it holds there. read(addr), if given, performs each data-side read (a
    bench that collects the port's responses itself passes its own). Returns
    the lines read.
    """
    read = _reader(dut, "up", read)
    geom = cache_geometry(dut)
    keep = {geom.l2_set(addr)} | set(avoid_l2_sets)
    aliases = fresh_aliases(
        addr,
        geom.l1d_way_bytes,
        geom.evicting_misses(geom.l1d_ways),
        avoid=lambda a: geom.l2_set(a) in keep,
    )
    for alias in aliases:
        await read(alias)
        await read(alias)
    return aliases


async def evict_l2(dut: Any, addr: int, read: Any = None) -> list[int]:
    """Push addr's L2 line out of the L2 with walker reads of its set.

    The walker port skips the L1s, and its probes find nothing at the new
    lines, so each read reaches the L2 at once. Each line is read twice, as
    in evict_l1d. read(addr), if given, performs each walker read. Returns
    the lines read.
    """
    read = _reader(dut, "wup", read)
    geom = cache_geometry(dut)
    aliases = fresh_aliases(addr, geom.l2_way_bytes, geom.evicting_misses(geom.l2_ways))
    for alias in aliases:
        await read(alias)
        await read(alias)
    return aliases


def _l1d_ways_state(dut: Any, addr: int) -> list[tuple[bool, bool, int]]:
    """Return (valid, dirty, tag) of every way of addr's L1D set."""
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    set_bits = int(l1.SetBits.value)
    tag_bits = int(l1.TagBits.value)
    index = (addr >> 5) & ((1 << set_bits) - 1)
    out = []
    for way in range(int(l1.WAYS.value)):
        entry = int(l1.gen_tag_block.gen_way[way].tag_array.ram[index].value)
        out.append(
            (
                bool((entry >> (tag_bits + 1)) & 1),
                bool((entry >> tag_bits) & 1),
                entry & ((1 << tag_bits) - 1),
            )
        )
    return out


def l1d_tag_state(dut: Any, addr: int) -> tuple[bool, bool]:
    """Return (held, dirty) for addr's line in the L1D, read from its tags."""
    set_bits = int(dut.cache_hierarchy.hart_cache.l1_cache.SetBits.value)
    expected_tag = addr >> (5 + set_bits)
    for valid, dirty, tag in _l1d_ways_state(dut, addr):
        if valid and tag == expected_tag:
            return (True, dirty)
    return (False, False)


def plru_victim(state: int, ways: int) -> int:
    """Return the tree pseudo-LRU victim way of a set (frost_cache plru_victim)."""
    node = 1
    for _ in range(ways.bit_length() - 1):
        node = 2 * node + ((state >> (node - 1)) & 1)
    return node - ways


def _next_victim_is(
    ways_state: list[tuple[bool, bool, int]], plru: int, expected_tag: int
) -> bool:
    """Report whether a set's next miss would evict the line with expected_tag.

    Mirrors frost_cache's victim choice with no miss pending in the set: the
    lowest invalid way, else the pseudo-LRU way.
    """
    invalid = [way for way, (valid, _, _) in enumerate(ways_state) if not valid]
    victim = invalid[0] if invalid else plru_victim(plru, len(ways_state))
    valid, _, tag = ways_state[victim]
    return valid and tag == expected_tag


def l1d_next_victim_is(dut: Any, addr: int) -> bool:
    """Report whether a miss in addr's L1D set would now evict addr's line."""
    l1 = dut.cache_hierarchy.hart_cache.l1_cache
    ways = int(l1.WAYS.value)
    set_bits = int(l1.SetBits.value)
    index = (addr >> 5) & ((1 << set_bits) - 1)
    plru = int(l1.gen_plru.plru_array.ram[index].value) if ways > 1 else 0
    return _next_victim_is(_l1d_ways_state(dut, addr), plru, addr >> (5 + set_bits))


def _l2_ways_state(dut: Any, addr: int) -> list[tuple[bool, bool, int]]:
    """Return (valid, dirty, tag) of every way of addr's L2 set.

    Reads the packed tag rows of the L2's simulation model, unpacking them
    as sdp_packed_tag_uram packs a set's ways (READ_WORDS = WAYS).
    """
    l2 = dut.cache_hierarchy.cluster_cache.l2_cache
    ways = int(l2.WAYS.value)
    set_bits = int(l2.SetBits.value)
    tag_bits = int(l2.TagBits.value)
    offset_bits = int(l2.OffsetBits.value)
    entry_bits = tag_bits + 2
    granules = (entry_bits + 8) // 9
    slots = 8 if granules <= 1 else 4 if granules <= 2 else 2 if granules <= 4 else 1
    addr_bits = set_bits + (ways.bit_length() - 1)
    slots = min(slots, 1 << addr_bits)
    slot_bits = 9 * granules
    row_words = min(ways, slots)
    groups_per_row = slots // row_words
    index = (addr >> offset_bits) & ((1 << set_bits) - 1)
    row, group = divmod(index, groups_per_row)
    tags = l2.gen_tag_ultra.tag_array
    storage = (
        "gen_clearable_storage"
        if int(tags.SUPPORT_BULK_CLEAR.value)
        else "gen_hardware_storage"
    )
    out = []
    for way in range(ways):
        bank, word = divmod(way, row_words)
        memory = getattr(tags.gen_bank[bank], storage).memory
        bits = int(memory[row].value)
        entry = (bits >> ((group * row_words + word) * slot_bits)) & (
            (1 << entry_bits) - 1
        )
        out.append(
            (
                bool((entry >> (tag_bits + 1)) & 1),
                bool((entry >> tag_bits) & 1),
                entry & ((1 << tag_bits) - 1),
            )
        )
    return out


def l2_next_victim_is(dut: Any, addr: int) -> bool:
    """Report whether a miss in addr's L2 set would now evict addr's L2 line."""
    l2 = dut.cache_hierarchy.cluster_cache.l2_cache
    ways = int(l2.WAYS.value)
    set_bits = int(l2.SetBits.value)
    offset_bits = int(l2.OffsetBits.value)
    index = (addr >> offset_bits) & ((1 << set_bits) - 1)
    plru = int(l2.gen_plru.plru_array.ram[index].value) if ways > 1 else 0
    return _next_victim_is(
        _l2_ways_state(dut, addr), plru, addr >> (offset_bits + set_bits)
    )


async def make_l1d_next_victim(
    dut: Any,
    addr: int,
    avoid_l2_sets: frozenset[int] = frozenset(),
    read: Any = None,
) -> list[int]:
    """Read new lines of addr's L1D set until its next miss would evict addr.

    addr's line must be in the L1D. Checks the RTL's tags and pseudo-LRU
    state before each line; it takes at most 2 * ways - 2 lines, each read
    twice as in evict_l1d. The reads lie in other L2 sets than addr's and
    avoid_l2_sets; read is as for evict_l1d. Returns the lines read.
    """
    read = _reader(dut, "up", read)
    geom = cache_geometry(dut)
    keep = {geom.l2_set(addr)} | set(avoid_l2_sets)
    assert l1d_tag_state(dut, addr)[0], f"0x{addr:08x} is not in the L1D"
    lines: list[int] = []
    while not l1d_next_victim_is(dut, addr):
        assert len(lines) < geom.evicting_misses(geom.l1d_ways), (
            f"0x{addr:08x} never became its set's next victim"
        )
        alias = fresh_aliases(
            addr, geom.l1d_way_bytes, 1, avoid=lambda a: geom.l2_set(a) in keep
        )[0]
        await read(alias)
        await read(alias)
        await FallingEdge(dut.i_clk)
        lines.append(alias)
    return lines


async def make_l2_next_victim(dut: Any, addr: int, read: Any = None) -> list[int]:
    """Walker-read new lines of addr's L2 set until its next miss evicts addr.

    addr's L2 line must be in the L2. Checks the RTL's tags and pseudo-LRU
    state before each line, each read twice; read is as for evict_l2.
    Returns the lines read.
    """
    read = _reader(dut, "wup", read)
    geom = cache_geometry(dut)
    lines: list[int] = []
    while not l2_next_victim_is(dut, addr):
        assert len(lines) < geom.evicting_misses(geom.l2_ways), (
            f"0x{addr:08x} never became its L2 set's next victim"
        )
        alias = fresh_aliases(addr, geom.l2_way_bytes, 1)[0]
        await read(alias)
        await read(alias)
        await FallingEdge(dut.i_clk)
        lines.append(alias)
    return lines


async def _setup(dut: Any) -> None:
    """Start the clock, reset, and wait out every level's tag-invalidate sweep."""
    Clock(dut.i_clk, CLOCK_PERIOD_NS, unit="ns").start()
    _clear_inputs(dut)
    _aliases_used.clear()
    dut.i_rst.value = 1
    for _ in range(4):
        await RisingEdge(dut.i_clk)
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    for _ in range(SWEEP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if (
            int(dut.o_up_req_ready.value) == 1
            and int(dut.o_iup_req_ready.value) == 1
            and int(dut.o_wup_req_ready.value) == 1
            and not _l2_sweeping(dut)
        ):
            return
    raise AssertionError("cache never became ready after reset (sweep stuck?)")


async def _port_transaction(
    dut: Any, port: str, *, write: bool, addr: int, wdata: int = 0, wstrb: int = 0
) -> int:
    """Run one tagged line transaction on an upstream port.

    Ports: "up" = D-side, "iup" = I-side, "wup" = page-table walker,
    "dma" = DMA.

    Returns the response's 256-bit rdata, which is don't-care for a write.
    Inputs are driven at falling edges so they are stable across the rising
    edge that samples them; ready / resp_valid are likewise sampled mid-cycle
    at falling edges. The request carries the port's next id and the response
    must echo it.
    """
    req_valid = getattr(dut, f"i_{port}_req_valid")
    req_ready = getattr(dut, f"o_{port}_req_ready")
    resp_valid = getattr(dut, f"o_{port}_resp_valid")
    resp_rdata = getattr(dut, f"o_{port}_resp_rdata")
    resp_id = getattr(dut, f"o_{port}_resp_id")
    req_id = next(_port_ids[port])

    await FallingEdge(dut.i_clk)
    req_valid.value = 1
    getattr(dut, f"i_{port}_req_write").value = 1 if write else 0
    getattr(dut, f"i_{port}_req_addr").value = addr
    getattr(dut, f"i_{port}_req_wdata").value = wdata
    getattr(dut, f"i_{port}_req_wstrb").value = wstrb
    getattr(dut, f"i_{port}_req_id").value = req_id
    # Ready can depend on the deposited request. Wait for it to settle;
    # a stale sample could miss acceptance and send the same id twice.
    await Timer(1, unit="ns")

    # Hold valid until a cycle where ready is high: that rising edge fires.
    for cycle in range(RESP_TIMEOUT_CYCLES):
        if int(req_ready.value) == 1:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(f"{port} request never accepted (addr=0x{addr:08x})")

    await FallingEdge(dut.i_clk)  # Cycle after acceptance
    req_valid.value = 0

    for cycle in range(RESP_TIMEOUT_CYCLES):
        if int(resp_valid.value) == 1:
            got_id = int(resp_id.value)
            assert got_id == req_id, (
                f"{port} response id {got_id} != request id {req_id} (addr=0x{addr:08x})"
            )
            return int(resp_rdata.value)
        await FallingEdge(dut.i_clk)
    raise AssertionError(f"no {port} response (addr=0x{addr:08x}, write={write})")


async def _line_transaction(
    dut: Any, *, write: bool, addr: int, wdata: int = 0, wstrb: int = 0
) -> int:
    """Run one D-side line transaction (see _port_transaction)."""
    return await _port_transaction(
        dut, "up", write=write, addr=addr, wdata=wdata, wstrb=wstrb
    )


class ReferenceModel:
    """Byte reference with zero defaults or snapshots of a supplied backing array."""

    def __init__(self, dut: Any | None = None) -> None:
        """Use the supplied backing array for each line's first access."""
        self._memory = dut.main_memory.memory if dut is not None else None
        self._bytes: dict[int, int] = {}

    def _snapshot_line(self, addr: int) -> None:
        """Capture a line before its first modeled read or write."""
        if addr in self._bytes:
            return
        for offset in range(0, LINE_BYTES, 4):
            word = 0
            if self._memory is not None:
                index = ((addr + offset) >> 2) % len(self._memory)
                word = int(self._memory[index].value)
            for byte in range(4):
                self._bytes[addr + offset + byte] = (word >> (8 * byte)) & 0xFF

    def write_line(self, addr: int, wdata: int, wstrb: int) -> None:
        """Apply a strobed 32-byte line write at addr."""
        self._snapshot_line(addr)
        for b in range(LINE_BYTES):
            if (wstrb >> b) & 1:
                self._bytes[addr + b] = (wdata >> (8 * b)) & 0xFF

    def capture_region(self, addr: int, size: int) -> None:
        """Capture every line in a region before traffic can change its bytes."""
        assert addr % LINE_BYTES == 0 and size % LINE_BYTES == 0
        for offset in range(0, size, LINE_BYTES):
            self._snapshot_line(addr + offset)

    def read_line(self, addr: int) -> int:
        """Return the 32-byte line at addr as a little-endian integer."""
        self._snapshot_line(addr)
        value = 0
        for b in range(LINE_BYTES):
            value |= self._bytes[addr + b] << (8 * b)
        return value


def _line_int(data: bytes) -> int:
    return int.from_bytes(data, "little")


def _new_perf_counts() -> dict[str, dict[str, int]]:
    """Create zeroed per-bundle event/cycle totals."""
    return {
        bundle: {field: 0 for field in widths}
        for bundle, (_, widths) in PERF_BUNDLES.items()
    }


def _bundle_fields(raw: int, bundle: str) -> dict[str, int]:
    """Unpack one bundle of a packed hierarchy event value."""
    shift, widths = PERF_BUNDLES[bundle]
    shift += sum(widths.values())
    fields = {}
    for field, width in widths.items():
        shift -= width
        fields[field] = (raw >> shift) & ((1 << width) - 1)
    return fields


def _sample_perf_events(dut: Any, counts: dict[str, dict[str, int]]) -> None:
    """Accumulate one cycle of the packed hierarchy event bundle.

    Pulse fields add 0/1; the outstanding-miss counts add their value, so the
    totals are the slot-cycle integrals the aggregator's *_CYCLES_SUM keep.
    """
    raw = int(dut.o_perf_events.value)
    for bundle in PERF_BUNDLES:
        for field, value in _bundle_fields(raw, bundle).items():
            counts[bundle][field] += value


async def _monitor_perf_events(
    dut: Any, counts: dict[str, dict[str, int]], stop: list[bool]
) -> None:
    """Sample registered cache events once per cycle until requested to stop."""
    while True:
        await FallingEdge(dut.i_clk)
        if stop[0]:
            return
        _sample_perf_events(dut, counts)


def _copy_perf_counts(
    counts: dict[str, dict[str, int]],
) -> dict[str, dict[str, int]]:
    """Take a value copy of monitor totals."""
    return {level: dict(values) for level, values in counts.items()}


def _perf_field(dut: Any, level: str, field: str) -> int:
    """Read one field of one bundle from the packed hierarchy event bundle."""
    return _bundle_fields(int(dut.o_perf_events.value), level)[field]


async def _check_read(dut: Any, model: ReferenceModel, addr: int) -> None:
    expected = model.read_line(addr)
    got = await _line_transaction(dut, write=False, addr=addr)
    assert got == expected, (
        f"read mismatch @0x{addr:08x}: got 0x{got:064x} expected 0x{expected:064x}"
    )


@cocotb.test()
async def test_smoke_write_read(dut: Any) -> None:
    """Whole-line write then read back (allocate-without-fetch + read hit)."""
    await _setup(dut)
    model = ReferenceModel(dut)
    addr = SMOKE_BASE + 0x40
    wdata = _line_int(bytes(range(32)))
    model.write_line(addr, wdata, (1 << LINE_BYTES) - 1)
    await _line_transaction(
        dut, write=True, addr=addr, wdata=wdata, wstrb=(1 << LINE_BYTES) - 1
    )
    await _check_read(dut, model, addr)


async def _read_cycles(dut: Any, port: str, addr: int) -> int:
    """Return the cycles from a read's acceptance to its response on a port.

    Counts the falling edges after the accepting rising edge, up to the
    first where the response is valid: n means the requester samples the
    response on the n-th rising edge after the request's.
    """
    req_valid = getattr(dut, f"i_{port}_req_valid")
    req_ready = getattr(dut, f"o_{port}_req_ready")
    resp_valid = getattr(dut, f"o_{port}_resp_valid")
    resp_id = getattr(dut, f"o_{port}_resp_id")
    req_id = next(_port_ids[port])

    await FallingEdge(dut.i_clk)
    req_valid.value = 1
    getattr(dut, f"i_{port}_req_write").value = 0
    getattr(dut, f"i_{port}_req_addr").value = addr
    getattr(dut, f"i_{port}_req_id").value = req_id
    await Timer(1, unit="ns")
    for _ in range(RESP_TIMEOUT_CYCLES):
        if int(req_ready.value) == 1:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(f"{port} request never accepted (addr=0x{addr:08x})")

    for cycles in range(1, RESP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        req_valid.value = 0
        if int(resp_valid.value) == 1:
            assert int(resp_id.value) == req_id, f"{port} response for another id"
            return cycles
    raise AssertionError(f"no {port} response (addr=0x{addr:08x})")


@cocotb.test()
async def test_l1_read_hits_answer_in_three_cycles(dut: Any) -> None:
    """An L1D or L1I read hit answers as a direct-mapped cache's would."""
    await _setup(dut)
    model = ReferenceModel(dut)
    addr = LATENCY_BASE + 0x40
    wdata = _line_int(bytes(range(64, 96)))
    model.write_line(addr, wdata, (1 << LINE_BYTES) - 1)
    await _line_transaction(
        dut, write=True, addr=addr, wdata=wdata, wstrb=(1 << LINE_BYTES) - 1
    )
    await _check_read(dut, model, addr)
    for _ in range(8):
        await FallingEdge(dut.i_clk)
    assert await _read_cycles(dut, "up", addr) == L1_READ_HIT_CYCLES
    # The L1I's first read misses and fills; the second hits.
    await _port_transaction(dut, "iup", write=False, addr=addr)
    for _ in range(8):
        await FallingEdge(dut.i_clk)
    assert await _read_cycles(dut, "iup", addr) == L1_READ_HIT_CYCLES


@cocotb.test()
async def test_partial_write_merges_on_miss(dut: Any) -> None:
    """A sparse-strobe write miss must fetch and preserve untouched bytes."""
    await _setup(dut)
    model = ReferenceModel(dut)
    addr = PARTIAL_BASE + 5 * LINE_BYTES
    wdata = _line_int(bytes([0xAB] * 32))
    wstrb = 0x0000_F00F  # bytes 0-3 and 12-15
    model.write_line(addr, wdata, wstrb)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=wstrb)
    await _check_read(dut, model, addr)


@cocotb.test()
async def test_dirty_eviction_roundtrip(dut: Any) -> None:
    """Lines sharing one L1 set: every dirty victim must survive eviction."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    # Lines 1 KiB (the L1 size) apart share a set at any number of ways; 12
    # tags overflow it.
    addrs = [EVICT_BASE + 3 * LINE_BYTES + tag * 1024 for tag in range(12)]
    for i, addr in enumerate(addrs):
        wdata = _line_int(bytes([(i * 7 + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    for addr in addrs:
        await _check_read(dut, model, addr)


@cocotb.test()
async def test_write_response_ownership(dut: Any) -> None:
    """Check B prerequisites and faulty replay controls on one dirty eviction."""
    await _setup(dut)
    trace: list[WriteEdge] = []

    async def record() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            await ReadOnly()
            edge = WriteEdge.sample(dut, "axi_", "axi_")
            if edge.aw is not None:
                assert int(dut.axi_awaddr.value) == RESPONSE_BASE - BASE_ADDR
            if edge.active:
                trace.append(edge)

    monitor = cocotb.start_soon(record())
    data = _line_int(bytes(range(LINE_BYTES)))
    await _line_transaction(
        dut, write=True, addr=RESPONSE_BASE, wdata=data, wstrb=(1 << LINE_BYTES) - 1
    )
    await evict_l1d(dut, RESPONSE_BASE)
    await evict_l2(dut, RESPONSE_BASE)
    await _settle(dut)
    assert await _line_transaction(dut, write=False, addr=RESPONSE_BASE) == data
    monitor.cancel()
    check_single_write(trace)


@cocotb.test()
async def test_word_strobe_writes(dut: Any) -> None:
    """4-byte strobe groups in every word lane (cached_tier_adapter's word-store pattern)."""
    await _setup(dut)
    model = ReferenceModel(dut)
    addr = STROBE_BASE + 64 * LINE_BYTES
    for lane in range(8):
        word = 0x1111_0000 * 0 + (0xC0DE_0000 | lane)
        wdata = word << (32 * lane)
        wstrb = 0xF << (4 * lane)
        model.write_line(addr, wdata, wstrb)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=wstrb)
    await _check_read(dut, model, addr)


@cocotb.test()
async def test_random_traffic_vs_model(dut: Any) -> None:
    """Randomized reads/writes over a window far larger than both caches."""
    await _setup(dut)
    model = ReferenceModel(dut)
    # Capture untouched bytes before traffic can alter another line.
    model.capture_region(RANDOM_BASE, WINDOW_LINES * LINE_BYTES)
    rng = random.Random(random.getrandbits(32))
    full = (1 << LINE_BYTES) - 1

    for _ in range(1200):
        line = rng.randrange(WINDOW_LINES)
        addr = RANDOM_BASE + line * LINE_BYTES
        if rng.random() < 0.55:
            wdata = rng.getrandbits(256)
            style = rng.random()
            if style < 0.4:
                wstrb = full  # whole line (eviction-shaped)
            elif style < 0.8:
                wstrb = 0xF << (4 * rng.randrange(8))  # one word (a CPU word store)
            else:
                wstrb = rng.getrandbits(32)  # arbitrary sparse bytes
                if wstrb == 0:
                    wstrb = 1
            model.write_line(addr, wdata, wstrb)
            await _line_transaction(
                dut, write=True, addr=addr, wdata=wdata, wstrb=wstrb
            )
        else:
            await _check_read(dut, model, addr)

    # Final sweep: every 7th line of the window must read back exactly.
    for line in range(0, WINDOW_LINES, 7):
        await _check_read(dut, model, RANDOM_BASE + line * LINE_BYTES)


@cocotb.test()
async def test_thrash_same_index(dut: Any) -> None:
    """Six tags on one L1 set, more than it holds: continuous evict/fill."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    index_addr = THRASH_BASE + 9 * LINE_BYTES
    tags = [index_addr + t * 1024 for t in range(6)]
    for rep in range(8):
        for t, addr in enumerate(tags):
            wdata = _line_int(bytes([(rep * 31 + t * 5 + b) & 0xFF for b in range(32)]))
            model.write_line(addr, wdata, full)
            await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
        for addr in tags:
            await _check_read(dut, model, addr)


async def _settle(dut: Any, cycles: int = 80) -> None:
    """Let deferred work (writeback slots, fills) drain through the hierarchy."""
    for _ in range(cycles):
        await FallingEdge(dut.i_clk)


async def _force_l1d_writeback(dut: Any, addr: int) -> None:
    """Evict addr's L1 line so its dirty data reaches the shared level.

    Reads of new lines of its set (evict_l1d) force the writeback that makes
    the data visible to L1I fills. A read can complete before the writeback
    slot drains, so wait for it to reach the shared level.
    """
    await evict_l1d(dut, addr)
    await _settle(dut)


@cocotb.test()
async def test_iport_reads_written_back_data(dut: Any) -> None:
    """The I-side reads D-side data once it reaches the shared level."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    addr = IFETCH_BASE + 5 * LINE_BYTES
    wdata = _line_int(bytes([(0x42 + b) & 0xFF for b in range(32)]))
    model.write_line(addr, wdata, full)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    await _force_l1d_writeback(dut, addr)

    got = await _port_transaction(dut, "iup", write=False, addr=addr)
    assert got == model.read_line(addr), f"iup read mismatch @0x{addr:08x}"

    # Second read returns identical data (now an L1I hit).
    got2 = await _port_transaction(dut, "iup", write=False, addr=addr)
    assert got2 == got


@cocotb.test()
async def test_iport_does_not_snoop_l1d_dirty(dut: Any) -> None:
    """L1D-dirty data is invisible to the I-side.

    The I-side fills from the shared level below the arbiter; fence.i exists
    to force dirty data down before refetching.
    """
    await _setup(dut)
    addr = ISTALE_BASE + 9 * LINE_BYTES
    initial_data = ReferenceModel(dut).read_line(addr)
    full = (1 << LINE_BYTES) - 1
    wdata = _line_int(bytes([0xAA] * 32))
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)

    # The line is dirty in L1D and has never been written back: the I-side
    # fill comes from the shared level's initial contents.
    got = await _port_transaction(dut, "iup", write=False, addr=addr)
    assert got == initial_data, (
        f"iup unexpectedly observed dirty L1D data @0x{addr:08x}"
    )


@cocotb.test()
async def test_mixed_id_traffic(dut: Any) -> None:
    """Concurrent D-side write/read traffic and I-side reads stay isolated."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    rng = random.Random(random.getrandbits(32))

    # Phase 1: D-side writes the I-region with known patterns and an aliasing
    # region twice the L1 size, then pushes every I-region line out of the
    # L1D so it is written back to the shared level (writes alone would only
    # replace each other: bimodal insertion keeps an untouched fill the next
    # victim).
    icode_lines = 16
    for line in range(icode_lines):
        addr = MIXED_BASE + line * LINE_BYTES
        wdata = _line_int(bytes([(line * 11 + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    for line in range(64):  # 2 KiB worth of aliases (L1 = 1 KiB)
        addr = MIXED_BASE + 0x10000 + line * LINE_BYTES
        wdata = _line_int(bytes([(0x77 + line + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    for line in range(icode_lines):
        await _force_l1d_writeback(dut, MIXED_BASE + line * LINE_BYTES)

    # Phase 2: hammer both ports concurrently.
    async def _d_master() -> None:
        for _ in range(120):
            line = rng.randrange(64)
            addr = MIXED_BASE + 0x10000 + line * LINE_BYTES
            if rng.random() < 0.5:
                wdata = rng.getrandbits(256)
                model.write_line(addr, wdata, full)
                await _line_transaction(
                    dut, write=True, addr=addr, wdata=wdata, wstrb=full
                )
            else:
                got = await _line_transaction(dut, write=False, addr=addr)
                assert got == model.read_line(addr)

    async def _i_master() -> None:
        for _ in range(120):
            line = rng.randrange(icode_lines)
            addr = MIXED_BASE + line * LINE_BYTES
            got = await _port_transaction(dut, "iup", write=False, addr=addr)
            assert got == model.read_line(addr), f"iup mismatch @0x{addr:08x}"

    tasks = [cocotb.start_soon(_d_master()), cocotb.start_soon(_i_master())]
    for task in tasks:
        await task


@cocotb.test()
async def test_ports_overlap_below_arbiter(dut: Any) -> None:
    """D and I misses overlap at the L2 without a grant lock.

    The outstanding-miss count must reach 2, and both responses must return
    the requested data and id.
    """
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    d_addr = OVERLAP_BASE + 3 * LINE_BYTES
    i_addr = OVERLAP_BASE + 9 * LINE_BYTES
    d_data = _line_int(bytes([0xD0 + b for b in range(32)]))
    i_data = _line_int(bytes([0x10 + b for b in range(32)]))
    for addr, data in ((d_addr, d_data), (i_addr, i_data)):
        model.write_line(addr, data, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=data, wstrb=full)
    # Push both lines out of the L1D and the L2 with reads of new lines of
    # their sets, so the demand misses find clean victims and send only fills
    # downstream.
    for addr in (d_addr, i_addr):
        await _force_l1d_writeback(dut, addr)
    for addr in (d_addr, i_addr):
        await evict_l2(dut, addr)

    done_cycle: dict[str, int] = {}
    cycle = [0]
    peak_l2_misses = [0]

    async def _count_cycles() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            cycle[0] += 1
            peak_l2_misses[0] = max(
                peak_l2_misses[0], _perf_field(dut, "l2", "miss_outstanding")
            )

    counter = cocotb.start_soon(_count_cycles())

    async def _read(port: str, addr: int, expected: int) -> None:
        got = await _port_transaction(dut, port, write=False, addr=addr)
        done_cycle[port] = cycle[0]
        assert got == expected, f"{port} read mismatch @0x{addr:08x}"

    tasks = [
        cocotb.start_soon(_read("up", d_addr, model.read_line(d_addr))),
        cocotb.start_soon(_read("iup", i_addr, model.read_line(i_addr))),
    ]
    for task in tasks:
        await task
    counter.cancel()

    spread = abs(done_cycle["up"] - done_cycle["iup"])
    dut._log.info(
        f"overlap test: responses {spread} cycles apart, "
        f"peak L2 misses outstanding {peak_l2_misses[0]}"
    )
    assert peak_l2_misses[0] >= 2, (
        f"the two misses never fetched at the L2 together (peak {peak_l2_misses[0]})"
    )


@cocotb.test()
async def test_walker_port_reads_shared_level(dut: Any) -> None:
    """The walker port reads what the shared level holds, uncached.

    A line written back from the L1D is visible to a walk; a repeat read
    returns the same data (there is no cache in front of the walker port,
    only the probe sequencer, so both reads go downstream and both must
    route their responses home by id alone).
    """
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    addr = WALK_BASE + 5 * LINE_BYTES
    wdata = _line_int(bytes([(0x9A + b) & 0xFF for b in range(32)]))
    model.write_line(addr, wdata, full)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    await _force_l1d_writeback(dut, addr)

    got = await _port_transaction(dut, "wup", write=False, addr=addr)
    assert got == model.read_line(addr), f"wup read mismatch @0x{addr:08x}"
    got2 = await _port_transaction(dut, "wup", write=False, addr=addr)
    assert got2 == got


@cocotb.test()
async def test_three_ports_overlap_below_arbiters(dut: Any) -> None:
    """D, I, and walker misses overlap through both arbiter levels.

    The L2 outstanding-miss count must reach 3, and each response must return
    the requested data and id.
    """
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    d_addr = WALK2_BASE + 3 * LINE_BYTES
    i_addr = WALK2_BASE + 9 * LINE_BYTES
    w_addr = WALK2_BASE + 15 * LINE_BYTES
    for addr, seed in ((d_addr, 0xD0), (i_addr, 0x10), (w_addr, 0xA0)):
        data = _line_int(bytes([(seed + b) & 0xFF for b in range(32)]))
        model.write_line(addr, data, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=data, wstrb=full)
    # Push the lines out of every cache level (see
    # test_ports_overlap_below_arbiter for the clean-victim rationale).
    for addr in (d_addr, i_addr, w_addr):
        await _force_l1d_writeback(dut, addr)
    for addr in (d_addr, i_addr, w_addr):
        await evict_l2(dut, addr)

    done_cycle: dict[str, int] = {}
    cycle = [0]
    peak_l2_misses = [0]

    async def _count_cycles() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            cycle[0] += 1
            peak_l2_misses[0] = max(
                peak_l2_misses[0], _perf_field(dut, "l2", "miss_outstanding")
            )

    counter = cocotb.start_soon(_count_cycles())

    async def _read(port: str, addr: int, expected: int) -> None:
        got = await _port_transaction(dut, port, write=False, addr=addr)
        done_cycle[port] = cycle[0]
        assert got == expected, f"{port} read mismatch @0x{addr:08x}"

    tasks = [
        cocotb.start_soon(_read("up", d_addr, model.read_line(d_addr))),
        cocotb.start_soon(_read("iup", i_addr, model.read_line(i_addr))),
        cocotb.start_soon(_read("wup", w_addr, model.read_line(w_addr))),
    ]
    for task in tasks:
        await task
    counter.cancel()

    spread = max(done_cycle.values()) - min(done_cycle.values())
    dut._log.info(
        f"3-port overlap: responses {spread} cycles apart, "
        f"peak L2 misses outstanding {peak_l2_misses[0]}"
    )
    assert peak_l2_misses[0] >= 3, (
        f"the three misses never fetched at the L2 together (peak {peak_l2_misses[0]})"
    )


@cocotb.test()
async def test_walker_mixed_id_traffic(dut: Any) -> None:
    """All three masters hammer concurrently; ids route every response home."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    rng = random.Random(random.getrandbits(32))

    # Stable region for the read-only masters, pushed out of the L1D to the
    # shared level (as in test_mixed_id_traffic).
    walk_lines = 16
    for line in range(walk_lines):
        addr = WALK3_BASE + line * LINE_BYTES
        wdata = _line_int(bytes([(line * 7 + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    for line in range(64):
        addr = WALK3_BASE + 0x10000 + line * LINE_BYTES
        wdata = _line_int(bytes([(0x55 + line + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    for line in range(walk_lines):
        await _force_l1d_writeback(dut, WALK3_BASE + line * LINE_BYTES)

    async def _d_master() -> None:
        for _ in range(100):
            line = rng.randrange(64)
            addr = WALK3_BASE + 0x10000 + line * LINE_BYTES
            if rng.random() < 0.5:
                wdata = rng.getrandbits(256)
                model.write_line(addr, wdata, full)
                await _line_transaction(
                    dut, write=True, addr=addr, wdata=wdata, wstrb=full
                )
            else:
                got = await _line_transaction(dut, write=False, addr=addr)
                assert got == model.read_line(addr)

    async def _ro_master(port: str) -> None:
        for _ in range(100):
            line = rng.randrange(walk_lines)
            addr = WALK3_BASE + line * LINE_BYTES
            got = await _port_transaction(dut, port, write=False, addr=addr)
            assert got == model.read_line(addr), f"{port} mismatch @0x{addr:08x}"

    tasks = [
        cocotb.start_soon(_d_master()),
        cocotb.start_soon(_ro_master("iup")),
        cocotb.start_soon(_ro_master("wup")),
    ]
    for task in tasks:
        await task


async def _fence_sync(dut: Any) -> None:
    """Run one fence.i cache-sync handshake (hold sync until done rises)."""
    await FallingEdge(dut.i_clk)
    dut.i_fence_sync.value = 1
    for _ in range(SWEEP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if int(dut.o_fence_done.value) == 1:
            break
    else:
        raise AssertionError("fence sync never completed")
    dut.i_fence_sync.value = 0
    await FallingEdge(dut.i_clk)


@cocotb.test()
async def test_fence_sync_publishes_dirty_lines(dut: Any) -> None:
    """Fence sync alone (no manual eviction) makes L1D-dirty data fetchable.

    This is the property fence.i is built on: writeback-all pushes every
    dirty line to the level the I-side fills from, while the lines stay
    valid and clean on the D-side.
    """
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1

    addrs = [FENCE_BASE + line * LINE_BYTES for line in (0, 3, 17)]
    for i, addr in enumerate(addrs):
        wdata = _line_int(bytes([(0x30 + 13 * i + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)

    await _fence_sync(dut)

    for addr in addrs:
        got = await _port_transaction(dut, "iup", write=False, addr=addr)
        assert got == model.read_line(addr), f"iup stale after fence @0x{addr:08x}"

    # The lines stayed valid and clean on the D-side: reads still match, and
    # a re-dirtying write round-trips as usual.
    for addr in addrs:
        await _check_read(dut, model, addr)
    rewrite = _line_int(bytes([0x5C] * 32))
    model.write_line(addrs[0], rewrite, full)
    await _line_transaction(dut, write=True, addr=addrs[0], wdata=rewrite, wstrb=full)
    await _check_read(dut, model, addrs[0])


@cocotb.test()
async def test_fence_sync_invalidates_stale_l1i(dut: Any) -> None:
    """A line already cached in the L1I is refetched fresh after a fence."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    addr = FENCE2_BASE + 7 * LINE_BYTES

    # Prime the L1I with the line's pre-write contents.
    initial_data = model.read_line(addr)
    got = await _port_transaction(dut, "iup", write=False, addr=addr)
    assert got == initial_data

    # D-side writes new "code"; without a fence the L1I would keep hitting
    # on the stale line.
    wdata = _line_int(bytes([(0xC0 + b) & 0xFF for b in range(32)]))
    model.write_line(addr, wdata, full)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)

    await _fence_sync(dut)

    got = await _port_transaction(dut, "iup", write=False, addr=addr)
    assert got == model.read_line(addr), "L1I served stale data after fence"


@cocotb.test()
async def test_fence_waits_for_inflight_instruction_fill(dut: Any) -> None:
    """L1I invalidation waits for a held fill, then the line misses again."""
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    hart_cache = dut.cache_hierarchy.hart_cache
    addr = FENCE2_BASE + 0x40000 + 13 * l2_line_bytes(dut)

    # Warm another L2 line without dirtying anything. The L1D writeback walk
    # can finish while the held instruction fill below is still outstanding.
    warm = addr - l2_line_bytes(dut)
    assert await _port_transaction(
        dut, "iup", write=False, addr=warm
    ) == model.read_line(warm)
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    await _fire_read(dut, "iup", addr)
    fence = cocotb.start_soon(_fence_sync(dut))
    for _ in range(SWEEP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if int(hart_cache.fence_state_q.value) == FENCE_L1I_REQ:
            break
    else:
        raise AssertionError("the fence never reached its L1I request state")
    for _ in range(20):
        await FallingEdge(dut.i_clk)
        assert int(hart_cache.fence_state_q.value) == FENCE_L1I_REQ, (
            "L1I invalidation passed an outstanding instruction fill"
        )
        assert not int(hart_cache.l1i_cache.o_maint_busy.value), (
            "L1I maintenance started before its held fill drained"
        )
        assert _perf_field(dut, "l1i", "miss_outstanding") > 0
    dut.i_down_hold.value = 0
    await fence

    # Only after the fence, publish different bytes through the D-side and
    # its walker clean probe, without another L1I invalidation. A surviving
    # pre-fence fill would return the old bytes instead of missing in L1I.
    wdata = _line_int(bytes([(0x91 + 5 * b) & 0xFF for b in range(LINE_BYTES)]))
    model.write_line(addr, wdata, full)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
    assert await _port_transaction(
        dut, "wup", write=False, addr=addr
    ) == model.read_line(addr)
    counts = _new_perf_counts()
    stop = [False]
    monitor = cocotb.start_soon(_monitor_perf_events(dut, counts, stop))
    for _ in range(2):
        got = await _port_transaction(dut, "iup", write=False, addr=addr)
        assert got == model.read_line(addr), "pre-fence fill survived invalidation"
    await _settle(dut)
    stop[0] = True
    await monitor
    assert counts["l1i"]["miss"] == 1, "the first post-fence instruction read must miss"
    assert counts["l1i"]["hit"] == 1, (
        "only the second post-fence instruction read may hit"
    )


@cocotb.test()
async def test_walker_sees_dirty_l1d_lines(dut: Any) -> None:
    """The walker port is coherent with the L1D without any fence.

    A page-table store dirty in the L1D is visible to the next walk read:
    the walker sequencer probes the L1D (PROBE_CLEAN) before its read reaches
    the shared level, so the dirty copy is written back and ordered ahead of
    the read. The copy stays valid and clean, so a re-dirtying store hits and
    the following walk sees that store too, and a fence afterwards changes
    nothing a walk can observe. Linux publishes page tables without an
    sfence.vma (fill, fence w,w, point, use), which is why the walk cannot
    wait for the writeback-all.
    """
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    addr = WALK_BASE + 0x20000 + 11 * LINE_BYTES

    wdata = _line_int(bytes([(0xE0 + b) & 0xFF for b in range(32)]))
    model.write_line(addr, wdata, full)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)

    # Dirty in the L1D, never written back, and the walk sees it anyway.
    got = await _port_transaction(dut, "wup", write=False, addr=addr)
    assert got == model.read_line(addr), f"wup missed dirty L1D data @0x{addr:08x}"

    # The probe left the line valid and clean: a partial store re-dirties it
    # in place, and the next walk's probe finds a dirty hit again.
    wdata2 = _line_int(bytes([(0x5A ^ b) & 0xFF for b in range(32)]))
    wstrb2 = 0x0000_00F0  # Bytes 4-7
    model.write_line(addr, wdata2, wstrb2)
    await _line_transaction(dut, write=True, addr=addr, wdata=wdata2, wstrb=wstrb2)
    got = await _port_transaction(dut, "wup", write=False, addr=addr)
    assert got == model.read_line(addr), f"wup missed the re-dirtied line @0x{addr:08x}"

    await _fence_sync(dut)

    got = await _port_transaction(dut, "wup", write=False, addr=addr)
    assert got == model.read_line(addr), f"wup stale after fence @0x{addr:08x}"


class _WritebackHazardMonitor:
    """Count cycles when a writeback of the same line blocks progress.

    hit_stalls counts write hits held in T by stall_wb_snapshot.
    install_waits counts MS_WRITE entries blocked by mshr_wb_wait_q.
    Tests require nonzero counts to confirm that the hazards occurred.
    """

    MS_WRITE = 4  # mshr_state_e ordinal: FREE, PEND, SENT, MERGE, WRITE, ...

    def __init__(self, dut: Any) -> None:
        self._dut = dut
        self.hit_stalls = 0
        self.install_waits = 0
        self._task = cocotb.start_soon(self._run())

    async def _run(self) -> None:
        l1 = self._dut.cache_hierarchy.hart_cache.l1_cache
        num_mshr = int(l1.NUM_MSHR.value)
        while True:
            await FallingEdge(self._dut.i_clk)
            if int(l1.stall_wb_snapshot.value) == 1:
                self.hit_stalls += 1
            for i in range(num_mshr):
                if (
                    int(l1.mshr_state_q[i].value) == self.MS_WRITE
                    and int(l1.mshr_wb_wait_q[i].value) != 0
                ):
                    self.install_waits += 1

    def stop(self) -> None:
        self._task.cancel()


async def _fire_read(dut: Any, port: str, addr: int) -> None:
    """Present one read on a port and return once it has fired.

    Its response is never collected: the read exists only to occupy a miss
    slot of the L2 for one memory round trip, or for as long as the bench
    holds the level below.
    """
    req_id = next(_port_ids[port])
    await FallingEdge(dut.i_clk)
    getattr(dut, f"i_{port}_req_valid").value = 1
    getattr(dut, f"i_{port}_req_write").value = 0
    getattr(dut, f"i_{port}_req_addr").value = addr
    getattr(dut, f"i_{port}_req_id").value = req_id
    await Timer(1, unit="ns")
    for _ in range(RESP_TIMEOUT_CYCLES):
        if int(getattr(dut, f"o_{port}_req_ready").value) == 1:
            break
        await FallingEdge(dut.i_clk)
    else:
        raise AssertionError(f"{port} request never accepted (addr=0x{addr:08x})")
    await FallingEdge(dut.i_clk)
    getattr(dut, f"i_{port}_req_valid").value = 0


async def _hold_shared_level(
    dut: Any, model: ReferenceModel, base: int, k: int
) -> None:
    """Submit five fills to the L2's four miss slots to delay the next miss.

    Interleave three early-acknowledged partial writes with two I-side reads,
    each on an L2 line of its own. A following writeback miss waits for a
    memory response. Distinct L1 sets avoid evictions and writebacks from
    this setup.
    """
    l2_line = l2_line_bytes(dut)
    lines = [base + (8 + 3 * k + n) * l2_line for n in range(3)]
    instr = [base + 0x800 + (2 * k + n) * l2_line for n in range(2)]
    await _line_transaction(dut, write=True, addr=lines[0], wdata=0, wstrb=1)
    model.write_line(lines[0], 0, 1)
    for addr in instr:
        await _fire_read(dut, "iup", addr)
    for addr in lines[1:]:
        await _line_transaction(dut, write=True, addr=addr, wdata=0, wstrb=1)
        model.write_line(addr, 0, 1)


async def _write_until_evicted(
    dut: Any, model: ReferenceModel, addr: int, seed: int, promote: bool = True
) -> list[int]:
    """Write whole new lines of addr's L1D set until addr's line leaves it.

    Whole-line writes install without a fetch, so each is acknowledged at
    once and the eviction follows the previous step closely. With promote,
    each line is read back after its install, a hit that makes it the set's
    most recently used (see evicting_misses); without it, only a line that
    is already its set's next victim leaves (a read back could wait on a
    held fill). Returns the lines written.
    """
    geom = cache_geometry(dut)
    full = (1 << LINE_BYTES) - 1
    written = []
    for n, alias in enumerate(
        fresh_aliases(addr, geom.l1d_way_bytes, geom.evicting_misses(geom.l1d_ways))
    ):
        data = _line_int(bytes([(seed + 7 * n + b) & 0xFF for b in range(32)]))
        model.write_line(alias, data, full)
        await _line_transaction(dut, write=True, addr=alias, wdata=data, wstrb=full)
        written.append(alias)
        # The acknowledgement can leave before the W stage's tag write lands.
        for _ in range(2):
            await FallingEdge(dut.i_clk)
        if not l1d_tag_state(dut, addr)[0]:
            return written
        if promote:
            got = await _line_transaction(dut, write=False, addr=alias)
            assert got == data, f"0x{alias:08x} lost its whole-line write"
    raise AssertionError(f"0x{addr:08x} stayed in the L1D past {len(written)} misses")


@cocotb.test()
async def test_store_after_walker_probe_then_evict(dut: Any) -> None:
    """A store after a walk's probe must survive a subsequent eviction.

    PROBE_CLEAN snapshots a dirty line and leaves it valid and clean. A store
    must wait for that writeback's acknowledgement (stall_wb_snapshot), or
    an eviction could send a newer copy ahead of the snapshot.

    Use a fresh line that misses in L2 each round, and hold the L2 miss slots
    full so its snapshot writeback waits; then issue the store and eviction
    immediately after the probe. The monitor must see a stall,
    and every reader must see the store.
    """
    await _setup(dut)
    mon = _WritebackHazardMonitor(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    base = WALK_BASE + 0x30000
    hold_base = base + 0x8000

    for k in range(4):
        addr = base + k * 0x1000 + 7 * LINE_BYTES
        wdata = _line_int(bytes([(0xC0 + 3 * k + b) & 0xFF for b in range(32)]))
        model.write_line(addr, wdata, full)
        await _line_transaction(dut, write=True, addr=addr, wdata=wdata, wstrb=full)
        await _hold_shared_level(dut, model, hold_base, k)

        # The walk snapshots the dirty line; the store and the eviction chase it.
        walk = cocotb.start_soon(_port_transaction(dut, "wup", write=False, addr=addr))
        for _ in range(2 + k):
            await FallingEdge(dut.i_clk)
        store = _line_int(bytes([(0x11 * (k + 1) + b) & 0xFF for b in range(32)]))
        model.write_line(addr, store, 0x0000_FF00)
        await _line_transaction(
            dut, write=True, addr=addr, wdata=store, wstrb=0x0000_FF00
        )
        # Whole-line writes of new lines of its set evict it next.
        aliases = await _write_until_evicted(dut, model, addr, 0x3C + 16 * k)
        got = await walk
        assert got in (wdata, model.read_line(addr)), f"walk read torn @0x{addr:08x}"

        await _settle(dut)
        await _check_read(dut, model, addr)
        got = await _port_transaction(dut, "wup", write=False, addr=addr)
        assert got == model.read_line(addr), f"store lost below the L1D @0x{addr:08x}"
        for alias in aliases:
            await _check_read(dut, model, alias)

    mon.stop()
    assert mon.hit_stalls > 0, (
        "no store was ever held behind its line's pending writeback"
    )


@cocotb.test()
async def test_no_fetch_refill_waits_for_own_writeback(dut: Any) -> None:
    """A whole-line write waits for its line's pending eviction writeback.

    Without mshr_wb_wait_q, the no-fetch install could create a newer dirty
    copy whose eviction overtakes the old writeback. Protocol checks reject
    installs while a writeback of the same line remains pending.

    Use fresh lines that miss in L2, hold the L2 miss slots full, and hold
    the bridge so those fills, and with them the L1D's writebacks, wait.
    Whole-line writes of new lines of A's L1 set evict A; the whole-line
    write of A then evicts another line and must wait to install. The bridge
    is released, and more new lines evict A again. The monitor must see an
    install wait, and every reader must see the last write.
    """
    await _setup(dut)
    mon = _WritebackHazardMonitor(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    base = WALK3_BASE + 0x20000
    hold_base = base + 0x8000

    for k in range(4):
        a = base + k * 0x1000 + 5 * LINE_BYTES
        v0 = _line_int(bytes([(0x90 + 5 * k + b_) & 0xFF for b_ in range(32)]))
        model.write_line(a, v0, full)
        await _line_transaction(dut, write=True, addr=a, wdata=v0, wstrb=full)
        # A new line becomes the next victim (bimodal insertion), so make A
        # that before the bridge is held, while reads can still complete. The
        # acknowledgement leaves before the install lands.
        for _ in range(64):
            await FallingEdge(dut.i_clk)
            if l1d_tag_state(dut, a)[0]:
                break
        await make_l1d_next_victim(dut, a)
        await FallingEdge(dut.i_clk)
        dut.i_down_hold.value = 1
        await _hold_shared_level(dut, model, hold_base, k)

        # New lines X evict A (its snapshot goes to a slot) and install
        # without a fetch; the whole-line write of A evicts one of them and
        # must wait for A's snapshot to be acknowledged before it installs;
        # new lines C evict A again.
        xs = await _write_until_evicted(dut, model, a, 0x40 + 16 * k, promote=False)
        v1 = _line_int(bytes([(0x21 * (k + 1) + b_) & 0xFF for b_ in range(32)]))
        model.write_line(a, v1, full)
        await _line_transaction(dut, write=True, addr=a, wdata=v1, wstrb=full)
        waits_before = mon.install_waits
        await _settle(dut, 20)
        assert mon.install_waits > waits_before, (
            f"round {k}: A's install did not wait for its writeback"
        )
        await FallingEdge(dut.i_clk)
        dut.i_down_hold.value = 0
        cs = await _write_until_evicted(dut, model, a, 0x70 + 16 * k)

        await _settle(dut)
        await _check_read(dut, model, a)
        got = await _port_transaction(dut, "wup", write=False, addr=a)
        assert got == model.read_line(a), f"older writeback landed last @0x{a:08x}"
        for line in xs + cs:
            await _check_read(dut, model, line)

    mon.stop()
    assert mon.install_waits > 0, (
        "no install was ever held behind its line's pending writeback"
    )


# fence_state_e ordinal of FENCE_L1I_REQ (frost_hart_cache.sv): IDLE,
# L1D_REQ, L1D_WAIT, L1I_REQ, ...
FENCE_L1I_REQ = 3


@cocotb.test()
async def test_fence_request_raised_again_mid_sequence(dut: Any) -> None:
    """A repeated fence request requires a writeback covering intervening stores.

    Model a flush dropping sync after the L1D walk, then a store and a
    re-executed fence.i before the first sequence ends. The old sequence
    must not acknowledge the new request. Hold an L1I miss at the L2 with
    i_down_hold to delay invalidation, then check that the next fetch sees
    the store.
    """
    await _setup(dut)
    model = ReferenceModel(dut)
    full = (1 << LINE_BYTES) - 1
    hart_cache = dut.cache_hierarchy.hart_cache
    code = FENCE2_BASE + 0x20000 + 5 * LINE_BYTES
    held = FENCE2_BASE + 0x30000 + 9 * LINE_BYTES

    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 1
    await _fire_read(dut, "iup", held)

    # The first request: nothing is dirty, so the L1D walk ends at once and
    # the sequence waits in its L1I phase.
    dut.i_fence_sync.value = 1
    for _ in range(SWEEP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if int(hart_cache.fence_state_q.value) == FENCE_L1I_REQ:
            break
    else:
        raise AssertionError("the fence sequence never reached its L1I phase")
    # The flush drops the request, and a store then reaches the L1D. A
    # whole-line write installs without a fetch, so it completes while the
    # level below is held.
    dut.i_fence_sync.value = 0
    wdata = _line_int(bytes([(0x6B + 3 * b) & 0xFF for b in range(32)]))
    model.write_line(code, wdata, full)
    await _line_transaction(dut, write=True, addr=code, wdata=wdata, wstrb=full)
    # The re-executed fence.i raises the request again before the old
    # sequence has finished.
    await FallingEdge(dut.i_clk)
    assert int(hart_cache.fence_state_q.value) == FENCE_L1I_REQ, (
        "the old sequence left its L1I phase before the request came back"
    )
    dut.i_fence_sync.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_down_hold.value = 0
    for _ in range(SWEEP_TIMEOUT_CYCLES):
        await FallingEdge(dut.i_clk)
        if int(dut.o_fence_done.value) == 1:
            break
    else:
        raise AssertionError("fence sync never completed")
    dut.i_fence_sync.value = 0
    await _settle(dut)

    got = await _port_transaction(dut, "iup", write=False, addr=code)
    assert got == model.read_line(code), (
        "fence.i was answered by a sequence whose writeback missed the store"
    )


@cocotb.test()
async def test_fence_sync_idle_cache(dut: Any) -> None:
    """A fence with nothing dirty completes and disturbs nothing."""
    await _setup(dut)
    initial_data = ReferenceModel(dut).read_line(FENCE2_BASE)
    await _fence_sync(dut)
    await _fence_sync(dut)  # back-to-back syncs from idle
    got = await _port_transaction(dut, "iup", write=False, addr=FENCE2_BASE)
    assert got == initial_data


@cocotb.test()
async def test_perf_events_partition_known_traffic_and_exclude_maintenance(
    dut: Any,
) -> None:
    """Known hit/miss/eviction traffic partitions exactly; fence traffic is excluded."""
    await _setup(dut)
    counts = _new_perf_counts()
    stop = [False]
    monitor = cocotb.start_soon(_monitor_perf_events(dut, counts, stop))
    # Line reads each cache sends below, outside maintenance: the refills the
    # fill events must count.
    levels = {
        "l1i": dut.cache_hierarchy.hart_cache.l1i_cache,
        "l1d": dut.cache_hierarchy.hart_cache.l1_cache,
        "l2": dut.cache_hierarchy.cluster_cache.l2_cache,
    }
    down_reads = dict.fromkeys(levels, 0)

    async def _count_down_reads() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if stop[0]:
                return
            for level, cache in levels.items():
                if (
                    int(cache.o_down_req_valid.value)
                    and int(cache.i_down_req_ready.value)
                    and not int(cache.o_down_req_write.value)
                    and not int(cache.o_down_req_maintenance.value)
                ):
                    down_reads[level] += 1
                # Allocation precedes downstream acceptance. Consume its
                # event credit for each accepted read on every clock; the
                # equality after draining below rejects unused credits.
                assert down_reads[level] <= counts[level]["fill"], level

    reads_monitor = cocotb.start_soon(_count_down_reads())

    # One cold + one warm read on each L1 gives a deterministic 2 = 1 hit +
    # 1 miss partition. Keep the addresses on distinct L1 sets.
    d_addr = PERF_BASE + 1 * LINE_BYTES
    i_addr = PERF_BASE + 2 * LINE_BYTES
    model = ReferenceModel(dut)
    d_initial = model.read_line(d_addr)
    i_initial = model.read_line(i_addr)
    assert await _line_transaction(dut, write=False, addr=d_addr) == d_initial
    assert await _line_transaction(dut, write=False, addr=d_addr) == d_initial
    assert await _port_transaction(dut, "iup", write=False, addr=i_addr) == i_initial
    assert await _port_transaction(dut, "iup", write=False, addr=i_addr) == i_initial

    # Whole-line writes of new lines that share both an L1D set and an L2 set
    # (one L2 way apart, a multiple of the L1D way). The first L1D_WAYS fill
    # the L1D set and each later one evicts a dirty line. Those writebacks
    # miss in the L2 and fill its set, and the one past L2_WAYS evicts a dirty
    # L2 line: one positive, ordinary-traffic L2 writeback. L1D_WAYS lines
    # stay dirty in the L1D for the maintenance-exclusion check below.
    full = (1 << LINE_BYTES) - 1
    geom = cache_geometry(dut)
    assert geom.l2_way_bytes % geom.l1d_way_bytes == 0
    writes = geom.l1d_ways + geom.l2_ways + 1
    l1d_writebacks = writes - geom.l1d_ways
    for n in range(writes):
        await _line_transaction(
            dut,
            write=True,
            addr=PERF_BASE + 7 * LINE_BYTES + n * geom.l2_way_bytes,
            wdata=_line_int(bytes([(0x4A + 0x3B * n) & 0xFF] * LINE_BYTES)),
            wstrb=full,
        )

    await _settle(dut)
    await Timer(1, unit="ns")

    assert counts["l1i"]["access"] == 2
    assert counts["l1i"]["hit"] == 1
    assert counts["l1i"]["miss"] == 1
    assert counts["l1i"]["writeback"] == 0

    assert counts["l1d"]["access"] == 2 + writes
    assert counts["l1d"]["hit"] == 1
    assert counts["l1d"]["miss"] == 1 + writes
    assert counts["l1d"]["writeback"] == l1d_writebacks
    assert counts["l1d"]["miss_outstanding"] > 0

    assert counts["l1i"]["hit"] + counts["l1i"]["miss"] == counts["l1i"]["access"]
    assert counts["l1d"]["hit"] + counts["l1d"]["miss"] == counts["l1d"]["access"]

    # Cold D/I reads + the ordinary dirty L1D victims written to L2.
    assert counts["l2"]["access"] == 2 + l1d_writebacks
    assert counts["l2"]["hit"] == 0
    assert counts["l2"]["miss"] == 2 + l1d_writebacks
    assert counts["l2"]["writeback"] == 1
    assert counts["l2"]["miss_outstanding"] > 0
    assert counts["l2"]["hit"] + counts["l2"]["miss"] == counts["l2"]["access"]

    # Each victim writeback misses in the L2. With L2 lines wider than the
    # L1D's, it covers half of its line and fetches the line; with equal
    # lines it covers the whole line and allocates without a fetch.
    wide = l2_line_bytes(dut) > LINE_BYTES
    assert counts["l2_write"]["write_fill"] == (l1d_writebacks if wide else 0)
    assert (counts["l2_write"]["write_fill_outstanding"] > 0) == wide
    assert counts["l2_write"]["write_read_wait"] == 0
    assert counts["l2_write"]["write_read_waiting"] == 0

    # Refills: each L1's cold read fetches its line; the whole-line writes
    # allocate in the L1D without a fetch; the L2 fetches for the two cold
    # reads and, with wider lines, for each victim writeback. No level
    # prefetches. Every refill is one line read sent below.
    assert counts["l1i"]["fill"] == 1
    assert counts["l1d"]["fill"] == 1
    assert counts["l2"]["fill"] == 2 + (l1d_writebacks if wide else 0)
    for level in levels:
        assert counts[level]["fill"] == down_reads[level], level
        assert counts[level]["fill_prefetch"] == 0, level

    before_fence = _copy_perf_counts(counts)
    await _fence_sync(dut)
    await _settle(dut)
    await Timer(1, unit="ns")

    # The fence writes the L1D's dirty lines back; in the L2 they miss in a
    # set of dirty lines, fetch their lines when those are wider, and force
    # more L2 victim writebacks. Neither the walk nor that lower-level work is
    # ordinary traffic, so no event or miss-occupancy total may move.
    assert counts == before_fence

    stop[0] = True
    await FallingEdge(dut.i_clk)
    await monitor
    await reads_monitor


@cocotb.test()
async def test_l2_stall_events_exclude_fence_writebacks(dut: Any) -> None:
    """The L2's stall events leave out the stalls of fence.i writeback traffic.

    Fills held at the L2 (i_down_hold) make a fence's L1D writeback, which
    carries the maintenance bit, stall there: first on a conflict with a
    pending read fill of its own L2 line, then with every L2 miss slot taken
    by pending fills. A monitor of the L2's decision stage must see both
    stalls while the L2's conflict and slot-full events stay at zero. The
    bench's ordinary traffic never stalls at the L2, which the monitor
    checks too.
    """
    await _setup(dut)
    l2 = dut.cache_hierarchy.cluster_cache.l2_cache
    counts = _new_perf_counts()
    stop = [False]
    monitor = cocotb.start_soon(_monitor_perf_events(dut, counts, stop))
    stalls = {"maint_conflict": 0, "maint_full": 0, "plain": 0}

    async def _watch_l2_decisions() -> None:
        while True:
            await FallingEdge(dut.i_clk)
            if not int(l2.decide.value):
                continue
            conflict = (
                int(l2.stall_conflict.value)
                | int(l2.stall_ways.value)
                | int(l2.stall_wb_snapshot.value)
            )
            full = int(l2.stall_full.value)
            if int(l2.t_maint_q.value):
                stalls["maint_conflict"] += conflict
                stalls["maint_full"] += full
            else:
                stalls["plain"] += conflict | full

    watcher = cocotb.start_soon(_watch_l2_decisions())
    full = (1 << LINE_BYTES) - 1
    base = PERF_BASE + 0x20000

    async def _fence_behind_held_fills(
        dirty: int, reads: list[tuple[str, int]]
    ) -> None:
        """Dirty one L1D line, hold fills of `reads` at the L2, and fence."""
        wdata = _line_int(bytes([(0xA7 + b) & 0xFF for b in range(32)]))
        await _line_transaction(dut, write=True, addr=dirty, wdata=wdata, wstrb=full)
        await FallingEdge(dut.i_clk)
        dut.i_down_hold.value = 1
        for port, addr in reads:
            await _fire_read(dut, port, addr)
        await _settle(dut, 20)
        fence = cocotb.start_soon(_fence_sync(dut))
        await _settle(dut, 100)
        dut.i_down_hold.value = 0
        await fence
        await _settle(dut)

    # An L1I read miss on the dirty line's L2 line (its other half, or with
    # 32-byte L2 lines the line itself) is pending when the writeback
    # arrives: a write never merges into a read's miss slot.
    dirty = base + 5 * LINE_BYTES
    same_l2_line = dirty ^ LINE_BYTES if l2_line_bytes(dut) > LINE_BYTES else dirty
    await _fence_behind_held_fills(dirty, [("iup", same_l2_line)])
    # Two L1I misses, a walk and a DMA read take the L2's four miss slots.
    reads = base + 0x4000
    await _fence_behind_held_fills(
        base + 0x2000 + 6 * LINE_BYTES,
        [
            ("iup", reads + 9 * LINE_BYTES),
            ("iup", reads + 12 * LINE_BYTES),
            ("wup", reads + 15 * LINE_BYTES),
            ("dma", reads + 18 * LINE_BYTES),
        ],
    )

    stop[0] = True
    await FallingEdge(dut.i_clk)
    await monitor
    watcher.cancel()
    assert stalls["plain"] == 0, f"ordinary traffic stalled at the L2: {stalls}"
    assert stalls["maint_conflict"] > 0, (
        "the fence's writeback never met a conflict at the L2"
    )
    assert stalls["maint_full"] > 0, (
        "the fence's writeback never found the L2's miss slots full"
    )
    counted = (counts["l2"]["conflict_stall"], counts["l2"]["slot_full_stall"])
    assert counted == (0, 0), (
        f"the L2 counted {counted[0]} conflict stalls and {counted[1]} slot-full "
        "stalls of fence.i writebacks"
    )
    # Every L2 write here is a fence.i writeback: the first waits for the read
    # of its line, and with wider L2 lines the second fetches its line.
    assert set(counts["l2_write"].values()) == {0}, (
        f"the L2 counted fence.i writebacks as write costs: {counts['l2_write']}"
    )
