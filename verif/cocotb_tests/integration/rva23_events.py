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

"""Pure helpers for the code-publication, block-ownership and alias benches.

Nothing here imports cocotb, so tests/test_rva23_events.py exercises every
oracle, including its rejection of deliberately broken observations. The
benches in test_rva23_parcel_edges.py and test_rva23_alias_device.py supply
the observed events and call these checks.
"""

from __future__ import annotations

import os
from collections import Counter, deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import product
from typing import Any

from config import RVY_TAG_TABLE_BYTES

BASE = 0x8000_0000
# Cached memory: RVY's tag table takes the top of DDR.
APERTURE = (1 << 30) - RVY_TAG_TABLE_BYTES
END = BASE + APERTURE
SECTOR = 32
BLOCK = 64
PAGE = 4096
DEVICE = 0x4000_0000
# Wrong-path fetch lines after a stale target, plus the default
# L2_PREFETCH_DISTANCE (8) lines the prefetch agent reads ahead of them.
PREFETCH_LINES = 16

# Page indices of the physical coverage set: both ends, and for every bit of
# the 18-bit page index the page with only that bit set and the page with
# only that bit clear. The two sides of the half-aperture carry are 0x1ffff
# and 0x20000. The last page is 0x3ffff, or the one below RVY's tag table.
LAST_PAGE = APERTURE // PAGE - 1
PAGES = tuple(
    p
    for p in sorted(
        {0, LAST_PAGE}
        | {1 << k for k in range(18)}
        | {0x3FFFF ^ (1 << k) for k in range(18)}
    )
    if p <= LAST_PAGE
)
HALF_OFFSETS = (0, 2, 30, 32, 62, 64, 4094)
WORD_OFFSETS = (0, 28, 32, 60, 64, 4092)
SITES = tuple([(o, 2) for o in HALF_OFFSETS] + [(o, 4) for o in WORD_OFFSETS])
# Block indices for 64-byte cache blocks, with the same bit-set pattern.
LAST_BLOCK = APERTURE // BLOCK - 1
BLOCKS = tuple(
    b
    for b in sorted(
        {0, LAST_BLOCK}
        | {1 << k for k in range(24)}
        | {0xFFFFFF ^ (1 << k) for k in range(24)}
    )
    if b <= LAST_BLOCK
)
CBO_KINDS = ("inval", "clean", "flush", "zero")
CBO_OFFSETS = (0, 31, 32, 63)

# Bounded default selections. The full spec sweep is chosen with FULL.
DEFAULT_PAGES = (0x00000, LAST_PAGE, 0x1FFFF, 0x20000)
DEFAULT_BLOCKS = (0x000000, LAST_BLOCK, 0x7FFFFF, 0x800000)
FULL_ENV = "FROST_RVA23_EDGES_FULL"


def full_sweep(environ: dict[str, str] | None = None) -> bool:
    """Select the unbounded spec sweep, which is far too long for a default run."""
    return (os.environ if environ is None else environ).get(FULL_ENV) == "1"


# ---------------------------------------------------------------- encodings


def c_j(offset: int) -> int:
    """Encode C.J. The offset is even and within +-2 KiB."""
    assert offset % 2 == 0 and -2048 <= offset <= 2046, offset
    o = offset & 0xFFF
    return (
        (0b101 << 13)
        | (o >> 11 & 1) << 12
        | (o >> 4 & 1) << 11
        | (o >> 8 & 3) << 9
        | (o >> 10 & 1) << 8
        | (o >> 6 & 1) << 7
        | (o >> 7 & 1) << 6
        | (o >> 1 & 7) << 3
        | (o >> 5 & 1) << 2
        | 0b01
    )


def decode_c_j(half: int) -> int | None:
    """Return the C.J offset, or None for any other parcel."""
    if half & 0xE003 != 0xA001:
        return None
    o = (
        (half >> 12 & 1) << 11
        | (half >> 11 & 1) << 4
        | (half >> 9 & 3) << 8
        | (half >> 8 & 1) << 10
        | (half >> 7 & 1) << 6
        | (half >> 6 & 1) << 7
        | (half >> 3 & 7) << 1
        | (half >> 2 & 1) << 5
    )
    return o - 0x1000 if o & 0x800 else o


def c_li(rd: int, imm: int) -> int:
    """Encode C.LI rd, imm."""
    assert 1 <= rd <= 31 and -32 <= imm <= 31
    i = imm & 0x3F
    return 0b010 << 13 | (i >> 5) << 12 | rd << 7 | (i & 31) << 2 | 0b01


def c_jr(rs: int) -> int:
    """Encode C.JR rs, a return through an untouched link register."""
    assert 1 <= rs <= 31
    return 0b100 << 13 | rs << 7 | 0b10


def jal(rd: int, offset: int) -> int:
    """Encode JAL rd, offset."""
    assert offset % 2 == 0 and -(1 << 20) <= offset < 1 << 20
    o = offset & 0x1FFFFF
    return (
        (o >> 20 & 1) << 31
        | (o >> 1 & 0x3FF) << 21
        | (o >> 11 & 1) << 20
        | (o >> 12 & 0xFF) << 12
        | rd << 7
        | 0x6F
    )


def decode_jal(word: int) -> tuple[int, int] | None:
    """Return (rd, offset) for JAL, or None."""
    if word & 0x7F != 0x6F:
        return None
    o = (
        (word >> 31 & 1) << 20
        | (word >> 21 & 0x3FF) << 1
        | (word >> 20 & 1) << 11
        | (word >> 12 & 0xFF) << 12
    )
    return word >> 7 & 31, o - (1 << 21) if o & (1 << 20) else o


# ------------------------------------------------------------------ strobes


def strobe(width: int, address: int) -> int:
    """Byte strobe of one write inside a 32-byte sector, which may not wrap."""
    lane = address & (SECTOR - 1)
    assert width in (1, 2, 4, 8, 16), width
    assert address % width == 0, f"{address:#x} is not aligned to {width}"
    assert lane + width <= SECTOR, f"{address:#x}+{width} wraps its sector"
    return ((1 << width) - 1) << lane


def check_strobe(width: int, address: int, observed: int) -> None:
    """Reject a strobe that differs from the aligned lane mask, including a wrap."""
    assert observed < 1 << SECTOR, f"strobe {observed:#x} wider than a sector"
    assert observed == strobe(width, address), (
        f"strobe {observed:#x} != {strobe(width, address):#x} at {address:#x}"
    )


# ------------------------------------------------------------ parcel images

OLD_RESULT = (10, 21)  # register and value written by the old landing pad
NEW_RESULT = (11, -9)  # a different register and value for the new pad
GUARD = c_li(12, 3)
OLD_DISTANCE = 128
NEW_DISTANCE = 324


@dataclass(frozen=True)
class Site:
    """One aligned parcel position and the images that replace each other."""

    page: int
    offset: int
    width: int

    def __post_init__(self) -> None:
        """Keep the whole parcel inside its page and inside the aperture."""
        assert self.width in (2, 4)
        assert 0 <= self.offset <= PAGE - self.width, "parcel offset outside page"
        assert self.offset % self.width == 0
        assert 0 <= self.page < APERTURE // PAGE

    @property
    def pc(self) -> int:
        """Physical address and virtual address of the parcel."""
        return BASE + (self.page << 12) + self.offset

    @property
    def sector(self) -> int:
        """32-byte sector holding the parcel."""
        return self.pc & ~(SECTOR - 1)

    @property
    def lane(self) -> int:
        """Byte lane of the parcel within its sector."""
        return self.pc & (SECTOR - 1)

    @property
    def strobe(self) -> int:
        """Coherent write strobe for exactly this parcel."""
        return strobe(self.width, self.pc)

    @property
    def sign(self) -> int:
        """Low offsets jump forward. Offsets near the end of the page jump back."""
        return 1 if self.offset < PAGE // 2 else -1

    @property
    def old_pad(self) -> int:
        """Landing address of the original parcel."""
        return self.pc + self.sign * OLD_DISTANCE

    @property
    def new_pad(self) -> int:
        """Landing address of the replacement parcel."""
        return self.pc + self.sign * NEW_DISTANCE

    @property
    def guard(self) -> int:
        """Stable compressed parcel on the in-range side of the site."""
        return self.pc + self.width if self.sign > 0 else self.pc - 2

    def image(self, which: str) -> bytes:
        """Instruction bytes of the old or new parcel."""
        assert which in ("old", "new")
        pad = self.sign * (OLD_DISTANCE if which == "old" else NEW_DISTANCE)
        if self.width == 2:
            return c_j(pad).to_bytes(2, "little")
        return jal(5 if which == "old" else 6, pad).to_bytes(4, "little")

    def bytes_at(self, which: str) -> dict[int, int]:
        """Return every defined byte in the neighbourhood for one parcel image."""
        mem: dict[int, int] = {}
        for pad, (reg, value) in (
            (self.old_pad, OLD_RESULT),
            (self.new_pad, NEW_RESULT),
        ):
            mem.update(enumerate(c_li(reg, value).to_bytes(2, "little"), pad))
            mem.update(enumerate(c_jr(1).to_bytes(2, "little"), pad + 2))
        mem.update(enumerate(GUARD.to_bytes(2, "little"), self.guard))
        mem.update(enumerate(self.image(which), self.pc))
        return mem

    def sectors(self) -> list[int]:
        """Distinct sectors holding any byte of the site, guard or either pad."""
        spans = (
            (self.pc, self.width),
            (self.guard, 2),
            (self.old_pad, 4),
            (self.new_pad, 4),
        )
        return sorted(
            {
                a & ~(SECTOR - 1)
                for start, size in spans
                for a in (start, start + size - 1)
            }
        )


def check_images(site: Site) -> None:
    """Prove the generated old and new images can be told apart at every level."""
    old, new = site.image("old"), site.image("new")
    assert len(old) == len(new) == site.width
    if site.width == 2:
        # Both bytes of the halfword differ, so a half-written parcel is visible.
        assert old[0] != new[0] and old[1] != new[1], (old.hex(), new.hex())
        assert decode_c_j(int.from_bytes(old, "little")) == site.sign * OLD_DISTANCE
        assert decode_c_j(int.from_bytes(new, "little")) == site.sign * NEW_DISTANCE
    else:
        # Both 16-bit halves change, and neither mixed word is either image.
        assert old[:2] != new[:2] and old[2:] != new[2:], (old.hex(), new.hex())
        assert decode_jal(int.from_bytes(old, "little")) == (
            5,
            site.sign * OLD_DISTANCE,
        )
        assert decode_jal(int.from_bytes(new, "little")) == (
            6,
            site.sign * NEW_DISTANCE,
        )
        assert classify(old[:2] + new[2:], old, new) == "hybrid"
        assert classify(new[:2] + old[2:], old, new) == "hybrid"
    # Pads must lie inside the same page as the site.
    page = site.pc & ~(PAGE - 1)
    for address in (site.old_pad, site.new_pad, site.guard):
        assert page <= address and address + 4 <= page + PAGE, hex(address)
    assert len({site.pc, site.old_pad, site.new_pad}) == 3
    assert OLD_RESULT != NEW_RESULT and OLD_RESULT[0] != NEW_RESULT[0]


def classify(observed: bytes, old: bytes, new: bytes) -> str:
    """Name a fetched parcel. Anything else, including a mixed one, is hybrid."""
    assert len(observed) == len(old) == len(new)
    if observed == old:
        return "old"
    if observed == new:
        return "new"
    return "hybrid"


@dataclass(frozen=True)
class Round:
    """One replacement: the image written, and the acceptance phase of the writer."""

    replacement: str
    phase: int


def rounds(index: int) -> tuple[Round, Round]:
    """Both replacement directions for site number index, with rotating phases."""
    return Round("new", index % 4), Round("old", (index + 2) % 4)


def selection(full: bool = False) -> dict[str, Any]:
    """Return the page, site and block selection and its exact case counts."""
    pages = PAGES if full else DEFAULT_PAGES
    blocks = BLOCKS if full else DEFAULT_BLOCKS
    sites = [Site(p, o, w) for p in pages for o, w in SITES]
    cbo = [
        (b, kind, offset)
        for b in blocks
        for kind, offset in product(CBO_KINDS, CBO_OFFSETS)
    ]
    return dict(
        pages=pages,
        sites=sites,
        races=2 * len(sites),
        blocks=blocks,
        cbo=cbo,
        doorbell=DOORBELLS,
    )


# --------------------------------------------------------------- race oracle


class IdQueues:
    """Bounded per-ID FIFOs of accepted requests, completed in response order."""

    def __init__(self, depth: int = 4) -> None:
        """Refuse a missing or unbounded history."""
        assert depth > 0
        self.depth = depth
        self.queues: dict[int, deque[tuple[int, int]]] = {}

    def accept(self, ident: int, cycle: int, address: int) -> None:
        """Record one request at its handshake, once."""
        q = self.queues.setdefault(ident, deque())
        assert len(q) < self.depth, f"ID {ident} has {len(q)} requests outstanding"
        q.append((cycle, address))

    def complete(self, ident: int) -> tuple[int, int]:
        """Return the (accept cycle, address) of the oldest request of an ID."""
        q = self.queues.get(ident)
        assert q, f"response for ID {ident} without a request"
        return q.popleft()

    def outstanding(self) -> int:
        """Count the requests that have not completed."""
        return sum(map(len, self.queues.values()))


@dataclass
class Fill:
    """One instruction fetch of the watched sector."""

    start: int  # cycle the instruction fetch request was accepted
    end: int  # cycle its response was presented
    parcel: bytes  # bytes of the site as returned


@dataclass
class RaceBins:
    """Count how each writer related to the fetch it raced against."""

    counts: Counter[str] = field(default_factory=Counter)
    misses: list[tuple[str, int, int, int]] = field(default_factory=list)
    stray: int = 0  # reads outside the neighbourhood that an earlier site explains
    reach: int = 0  # farthest of them, in lines after the earlier call target

    def record(self, key: str, fetch: int, writer: int, fill: int) -> str:
        """Bin one race. Anything but IF accept <= writer accept < fill is a miss."""
        if fetch <= writer < fill:
            kind = "overlap"
        elif writer < fetch:
            kind = "writer_first"
        else:
            kind = "fill_first"
        self.counts[kind] += 1
        if kind != "overlap":
            self.misses.append((key, fetch, writer, fill))
        return kind


def require_overlap(bins: RaceBins, minimum: int = 1) -> None:
    """Fail when the event stream does not contain a real overlap witness."""
    assert bins.counts["overlap"] >= minimum, (
        f"no overlap witness: {dict(bins.counts)} (need {minimum})"
    )


def assign_fills(
    fills: Sequence[Fill], retires: Sequence[int]
) -> tuple[list[Fill], int]:
    """Pick the fetch that supplied each retirement of the site.

    A call's fetch starts after the previous call retired and ends before this
    one retires. When the front end issues more than one such fetch the last
    is used, and the number of extra fetches is returned for the log. Every
    call needs a fetch: a retirement with none is a missing observation.
    """
    chosen: list[Fill] = []
    extra = 0
    previous = -1
    for call, retired in enumerate(retires):
        window = [f for f in fills if previous < f.start and f.end <= retired]
        assert window, f"call {call} retired at {retired} without a fetch of its sector"
        chosen.append(window[-1])
        extra += len(window) - 1
        previous = retired
    return chosen, extra


def check_no_hybrid(site: Site, fills: Sequence[Fill]) -> None:
    """Every fetch of the sector, used or not, returned a whole image."""
    old, new = site.image("old"), site.image("new")
    for fill in fills:
        assert classify(fill.parcel, old, new) != "hybrid", (
            f"fetch at {fill.start} returned hybrid {fill.parcel.hex()}"
        )


def in_range(address: int) -> bool:
    """Return True inside the DDR aperture or the device window."""
    return BASE <= address < END or DEVICE <= address < DEVICE + 0x1000_0000


def check_calls(
    site: Site,
    fills: Sequence[Fill],
    pads: Sequence[str],
    rounds_: Sequence[Round],
    writer_accepts: Sequence[int],
) -> list[str]:
    """Check every call of one program against the images and the accepted writes.

    Call 0 is the warm call before any write. Round i then has a call raced
    against its write (call 2i+1) and a call after completion and FENCE.I
    (call 2i+2). A raced call may fetch the complete old or the complete new
    parcel and must execute the landing pad of whatever it fetched. A call
    after synchronization may fetch only the replacement. A hybrid parcel is
    rejected even when the pad that it reaches happens to return.
    """
    n = 1 + 2 * len(rounds_)
    assert len(fills) == n, f"{len(fills)} fetches for {n} calls"
    assert len(pads) == n, f"{len(pads)} landing pads for {n} calls"
    assert len(writer_accepts) == len(rounds_)
    images = {"old": site.image("old"), "new": site.image("new")}
    state = "old"
    classes = []
    for call, fill in enumerate(fills):
        kind = classify(fill.parcel, images["old"], images["new"])
        assert kind != "hybrid", (
            f"call {call} fetched a hybrid parcel {fill.parcel.hex()} "
            f"from {images['old'].hex()}/{images['new'].hex()}"
        )
        if call == 0:
            assert kind == "old", f"warm call fetched {kind}"
        elif call % 2:
            rnd = rounds_[(call - 1) // 2]
            assert kind in (state, rnd.replacement), f"call {call} fetched {kind}"
        else:
            rnd = rounds_[call // 2 - 1]
            assert kind == rnd.replacement, f"synchronized call {call} fetched {kind}"
            state = rnd.replacement
        assert pads[call] == kind, (
            f"call {call} fetched {kind} but landed on {pads[call]}"
        )
        classes.append(kind)
    return classes


def expected_bytes(site: Site, final: str) -> dict[int, int]:
    """Every defined byte in the neighbourhood after the last replacement."""
    return site.bytes_at(final)


def check_sectors(site: Site, final: str, sectors: dict[int, bytes]) -> None:
    """Compare whole read-back sectors with the host model, including guards."""
    model = expected_bytes(site, final)
    for base, data in sectors.items():
        assert len(data) == SECTOR and base % SECTOR == 0
        want = bytes(model.get(base + i, 0) for i in range(SECTOR))
        assert data == want, f"sector {base:#x} {data.hex()} != {want.hex()}"
    assert set(site.sectors()) <= set(sectors), "missing read-back sector"


def allowed_axi(site: Site, boot: int, address: int) -> bool:
    """Accept device, boot and near-site accesses. A wrapped address is neither."""
    if DEVICE <= address < DEVICE + 0x1000_0000:
        return True
    if boot <= address < boot + PAGE:
        return True
    return BASE <= address < END and abs(address - site.pc) <= 2 * PAGE


def stale_distance(history: Sequence[Site], address: int) -> int | None:
    """Return the lines from the nearest earlier call target below an address.

    None means the address is outside the aperture or no earlier site called a
    line at or below it.
    """
    if not in_range(address):
        return None
    line = address // BLOCK
    gaps = [line - s.pc // BLOCK for s in history if line >= s.pc // BLOCK]
    return min(gaps, default=None)


def stale_target(history: Sequence[Site], address: int) -> bool:
    """Whether an earlier site explains a read outside the current neighbourhood.

    Reset leaves the indirect-target predictor tables alone, so a later site can
    still fetch the line an earlier site called before the real target resolves.
    The front end then runs on for a few lines and the L2 prefetch agent reads
    ahead of them, so a line up to PREFETCH_LINES after a call target qualifies.
    Any other address, an address outside the aperture, or any address when no
    site ran before, is unexplained.
    """
    gap = stale_distance(history, address)
    return gap is not None and gap <= PREFETCH_LINES


# ------------------------------------------------------------ block ownership


def cold_block(index: int) -> bytes:
    """Baseline bytes of one block. No byte is zero, and index changes the data."""
    return bytes(1 + ((37 * i + 53 * index) % 127) for i in range(BLOCK))


def dirty_block(index: int) -> bytes:
    """Return the different pattern stored over the baseline."""
    return bytes(b ^ 0x80 for b in cold_block(index))


def window(b: int) -> tuple[bool, bool]:
    """Which neighbouring guard blocks lie inside the aperture."""
    return b > 0, b < (APERTURE // BLOCK) - 1


def block_address(b: int) -> int:
    """Physical address of block b."""
    assert 0 <= b < APERTURE // BLOCK
    return BASE + b * BLOCK


def effect(kind: str) -> str:
    """Return the operation performed by the core, which flushes for CBO.INVAL."""
    return "flush" if kind == "inval" else kind


def expected_block(kind: str, b: int) -> tuple[bytes, bytes]:
    """Coherent bytes and AXI backing bytes of the operated block."""
    cold, dirty = cold_block(b), dirty_block(b)
    kind = effect(kind)
    visible = bytes(BLOCK) if kind == "zero" else dirty
    backing = dirty if kind in ("clean", "flush") else cold
    return visible, backing


def check_window(kind: str, b: int, coherent: bytes, backing: bytes) -> None:
    """Check the operated block and each in-range neighbour, byte for byte.

    Both views start with the lower guard when it exists, then the block, then
    the upper guard when it exists. Guards are never operated on: the CPU sees
    its dirty bytes and the backing still holds the baseline.
    """
    lo, hi = window(b)
    visible, stored = expected_block(kind, b)
    want_c = (
        (dirty_block(b - 1) if lo else b"")
        + visible
        + (dirty_block(b + 1) if hi else b"")
    )
    want_b = (
        (cold_block(b - 1) if lo else b"") + stored + (cold_block(b + 1) if hi else b"")
    )
    assert coherent == want_c, f"{kind} block {b:#x} coherent {coherent.hex()}"
    assert backing == want_b, f"{kind} block {b:#x} backing {backing.hex()}"


def check_transactions(
    kind: str, address: int, writes: Iterable[int], probes: Iterable[tuple[int, int]]
) -> None:
    """Check AXI write-backs and probe kinds for one operated block."""
    writes = list(writes)
    assert writes == ([address] if effect(kind) in ("clean", "flush") else []), (
        f"{kind} wrote back {[hex(w) for w in writes]}"
    )
    if kind != "zero":
        opcode = int(kind != "clean")
        assert sorted(probes) == [(opcode, address), (opcode, address + 32)], probes
    for _, a in probes:
        assert BASE <= a < END, f"probe {a:#x} outside the aperture"


# ------------------------------------------------------------------ doorbell

OLD_FLAG, NEW_FLAG = 0, 0x1D00_BE11
OLD_PAYLOAD, NEW_PAYLOAD = 0x0123_4567_89AB_CDEF, 0xFEDC_BA98_7654_3210
# (payload address, flag address): first and last blocks, different blocks.
DOORBELLS = tuple(
    (direction, payload, flag)
    for direction in ("cpu_to_peer", "peer_to_cpu")
    for payload, flag in ((BASE, BASE + BLOCK), (END - 2 * BLOCK, END - BLOCK))
)


def check_doorbell(observations: Sequence[tuple[int, int | None]]) -> None:
    """Check serial (flag, payload) observations, reading the flag first.

    The payload is read only after a new flag has been seen, so every entry
    carrying a payload must carry the new one. The flag may never go back.
    """
    seen_new = False
    for index, (flag, payload) in enumerate(observations):
        assert flag in (OLD_FLAG, NEW_FLAG), f"flag {flag:#x}"
        assert not (seen_new and flag == OLD_FLAG), (
            f"observation {index}: flag reverted"
        )
        if flag == NEW_FLAG:
            seen_new = True
            assert payload is not None, f"observation {index}: payload not read"
            assert payload == NEW_PAYLOAD, (
                f"observation {index}: flag is new but payload is {payload:#x}"
            )
        else:
            assert payload is None, f"observation {index}: payload read before flag"
    assert seen_new, "the new flag was never observed"


# -------------------------------------------------------- alias and DMA engine

ENGINE_BUSY, ENGINE_DONE, ENGINE_ERROR, ENGINE_IRQ = 1, 2, 4, 8
# Register offsets of the DMA test engine.
ENGINE_CTRL, ENGINE_SRC, ENGINE_DST, ENGINE_LEN = 0x00, 0x08, 0x0C, 0x10
ENGINE_MODE, ENGINE_STATUS_ADDR, ENGINE_STATUS_VALUE = 0x14, 0x1C, 0x20
MODE_STATUS = 1 << 1


def check_status_polls(values: Sequence[int]) -> None:
    """Require polled CTRL values to read BUSY alone, then one DONE value alone."""
    assert values, "the status register was never polled"
    assert len(values) >= 2, (
        f"only {len(values)} poll: the BUSY phase was never observed"
    )
    for index, value in enumerate(values[:-1]):
        assert value == ENGINE_BUSY, f"poll {index} before completion read {value:#x}"
    assert values[-1] == ENGINE_DONE, f"last poll read {values[-1]:#x}, not DONE alone"


def check_engine_registers(
    writes: Sequence[tuple[int, int]], setup: Sequence[tuple[int, int]]
) -> None:
    """Every register write, in order, is the setup followed by exactly one START."""
    want = [*setup, (ENGINE_CTRL, 1)]
    assert list(writes) == want, f"engine register writes {list(writes)} != {want}"


def check_engine_data(
    requests: Sequence[tuple[bool, int]], destination: int, length: int, status: int
) -> None:
    """Check that data writes cover the destination and the status write is last.

    Requests are (is_write, 32-byte aligned address) in acceptance order. The
    status write follows completion of every data write, so it is the last write.
    """
    writes = [a for is_write, a in requests if is_write]
    assert writes, "the engine wrote nothing"
    lines = {destination + o for o in range(0, length, SECTOR)}
    assert writes[-1] == status & ~(SECTOR - 1), (
        f"last write {writes[-1]:#x} is not the status"
    )
    data = writes[:-1]
    assert len(data) == len(lines), f"{len(data)} data writes for {len(lines)} sectors"
    assert set(data) == lines, (
        f"data writes {[hex(a) for a in data]} do not cover {sorted(map(hex, lines))}"
    )
    assert data == sorted(data), f"data writes out of order {[hex(a) for a in data]}"
    assert status & ~(SECTOR - 1) not in lines


def classify_window(ar: Sequence[int], release: int, rise: int) -> str:
    """Relate the cycle MTIP rose to one held alias read.

    ar holds the cycles the alias read's AXI request was accepted, release the
    cycle its response was first offered, and rise the cycle the timer
    interrupt was asserted. The interrupt lands "inside" the window when it
    rises after the request left and before the response was offered. The trap
    itself is taken later, at the load's commit point.
    """
    assert ar, "the alias read never reached DDR"
    assert release > ar[0], (
        f"response offered at {release} before the request at {ar[0]}"
    )
    if rise <= ar[0]:
        return "before"
    return "inside" if rise < release else "after"


def check_interrupt_contract(
    kind: str, where: str, launches: int, mepc: int, load_pc: int
) -> None:
    """Check the replay contract of a load that a timer interrupt caught outstanding.

    launches counts the CPU's alias requests for the line. A memory NC load is
    cancelled at its commit point and replayed, so it launches twice and the
    trap returns to the load. An IO load launches once and the trap returns
    to the next instruction. A launch count of two always pairs with a return
    to the load itself, and never with anything else.
    """
    assert where != "before", "the timer rose before the read launched; no cross"
    assert launches in (1, 2), f"{kind} alias read launched {launches} times"
    assert mepc in (load_pc, load_pc + 4), (
        f"trap returned to {mepc:#x} for a load at {load_pc:#x}"
    )
    assert (launches == 2) == (mepc == load_pc), (
        f"{launches} launches but the trap returned to {mepc:#x} for the load at {load_pc:#x}"
    )
    if kind == "IO":
        assert launches == 1 and mepc == load_pc + 4, (
            f"IO load launched {launches} times and resumed at {mepc:#x}"
        )
    elif where == "inside":
        assert launches == 2 and mepc == load_pc, (
            f"NC load caught outstanding launched {launches} times and resumed at {mepc:#x}"
        )


def check_alias_requests(kind: str, line: int, requests: Sequence[int]) -> None:
    """Require an IO read to reach DDR once. A replayable NC read may repeat."""
    assert requests, f"{kind} alias read never reached DDR"
    assert all(a == line for a in requests), (
        f"{kind} requests {[hex(a) for a in requests]}"
    )
    if kind == "IO":
        assert len(requests) == 1, f"IO alias read issued {len(requests)} requests"
    else:
        assert len(requests) <= 2, f"NC alias read issued {len(requests)} requests"


def check_exactly_once(commits: dict[int, list[Any]], pcs: Iterable[int]) -> None:
    """Each named instruction retired exactly once, so none ran twice after a trap."""
    for pc in pcs:
        assert len(commits.get(pc, [])) == 1, (
            f"pc {pc:#x} retired {len(commits.get(pc, []))} times"
        )
