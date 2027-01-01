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

"""Generate one unrolled hart program and its expected memory observations.

Each race has one coherent DMA writer. The hart writes disjoint bytes
before the racing loads, so no choice of serialization can lose those
bytes. For a naturally aligned load the rest must be one complete version.
A later load of the same word cannot move backwards. The first dependent
load after the device acknowledgement must see the final version.
"""

from dataclasses import dataclass, field
from random import Random

from encoders.instruction_encode import enc_csrrs, enc_i, enc_i_load, enc_r, enc_s
from models.rvy_cap_model import MASK64, ROOT_META
from testrig import atomics, cmo

BOOT = 0x8100_0000
TAGGED = 0x8200_0040
PUBLISH = 0x8200_0180
POP = 0x4000_0100
SECTOR = (1 << 32) - 1
FULL = (1 << 64) - 1
FENCE = 0x0FF0000F
ROOT = (ROOT_META << 64).to_bytes(16, "little")
INITIAL = bytes(range(64))


def merge(old: bytes, data: bytes, mask: int) -> bytes:
    """Apply a byte strobe to a line in increasing address order."""
    assert len(old) == len(data) == 64 and 0 < mask <= FULL
    return bytes(data[i] if mask >> i & 1 else old[i] for i in range(64))


def word(data: bytes | bytearray, offset: int) -> int:
    """Read one little-endian doubleword."""
    return int.from_bytes(data[offset : offset + 8], "little")


@dataclass(frozen=True)
class Write:
    """A DMA operation and the expected line after both writers finish."""

    address: int
    data: bytes
    mask: int
    before: bytes

    @property
    def after(self) -> bytes:
        """The complete image, including bytes untouched by DMA."""
        return merge(self.before, self.data, self.mask)

    def capability(self, offset: int) -> int:
        """All four granules start tagged. Any byte write clears its own tag."""
        tagged = (self.mask >> offset) & 0xFFFF == 0
        return int.from_bytes(self.after[offset : offset + 16], "little") | (
            int(tagged) << 128
        )


@dataclass(frozen=True)
class Load:
    """One expected result, optionally racing a specific DMA write."""

    rd: int
    value: int
    race: tuple[int, int, int] | None = None
    capability: bool = False


@dataclass
class History:
    """The earliest coherent version possible for each racing doubleword."""

    updated: set[tuple[int, int]] = field(default_factory=set)

    def check(
        self,
        pc: int,
        load: Load,
        actual: int,
        first: int,
        retired: int,
        windows: dict[int, tuple[int, int]],
    ) -> None:
        """Bound the choice by acceptance, completion and same-address order."""
        allowed = {load.value}
        if load.race:
            event, offset, after = load.race
            accepted, completed = windows[event]
            key = event, offset
            if first > completed or key in self.updated:
                allowed.clear()
            if retired >= accepted:
                allowed.add(after)
            if actual == after and after != load.value:
                self.updated.add(key)
        assert actual in allowed, (
            f"load at {pc:#x} x{load.rd} returned {actual:#x}, "
            f"expected {sorted(map(hex, allowed))} at cycles {first}..{retired}, "
            f"race={load.race}"
        )


@dataclass(frozen=True)
class Round:
    """The device schedule for three successive register reads."""

    fence: int
    published: bytes
    speculative: Write
    buffered: Write
    taken: bool


class Program:
    """Build instructions and an independent byte image in program order."""

    def __init__(self, seed: int, rounds: int) -> None:
        """Vary the tagged line and use four side-effecting device registers."""
        rng = Random(seed)
        self.words: list[int] = []
        self.loads: dict[int, Load] = {}
        self.skipped: set[int] = set()
        self.pops: list[tuple[int, int, int]] = []
        self.rounds: list[Round] = []
        self.image = bytearray(INITIAL)
        for rd, address in ((11, PUBLISH), (12, POP)):
            self.words.extend(op.word for op in atomics.set_address(rd, address))
        self.words += [enc_csrrs(8, 0x03F, 0), enc_i(3, 0, 0, 9)]  # DDC, divisor
        for index in range(rounds):
            self._round(rng, index)

    @property
    def pc(self) -> int:
        """Address of the next instruction."""
        return BOOT + 4 * len(self.words)

    def _read(self, instruction: int, expected: Load) -> None:
        self.loads[self.pc] = expected
        self.words.append(instruction)

    def _pop(self, offset: int, bit: int = 0) -> None:
        # The device removes one unique value for every accepted read.
        # DIVU by three exposes the chosen branch outcome in bit zero.
        value = 3 * ((1 << 60) + 2 * len(self.pops) + bit)
        self.pops.append((self.pc, POP + offset, value))
        self._read(enc_i_load(offset, 12, 3, 14), Load(14, value))

    def _store(self, offset: int, size: int, value: int) -> None:
        self.words.extend((enc_i(value, 0, 0, 5), enc_s(5, 11, size, offset)))
        width = 1 << size
        self.image[offset : offset + width] = (value & MASK64).to_bytes(8, "little")[
            :width
        ]

    def _race(self, write: Write, event: int, offset: int, base: int) -> None:
        # x13 holds the base plus one, dependent on the preceding POP.
        self._read(
            enc_i_load(offset - int(base == 13), base, 3, 7),
            Load(
                7,
                word(write.before, offset),
                (event, offset, word(write.after, offset)),
            ),
        )

    def _dependent_base(self) -> None:
        self.words += [enc_r(0, 14, 0, 3, 13), enc_r(0, 13, 10, 0, 13)]  # SLTU, ADD

    def _ly(self, base: int, offset: int, value: int) -> None:
        self._read(
            (enc_i_load(offset, base, 1, 6) & ~127) | 0x7B,
            Load(6, value, capability=True),
        )

    def _round(self, rng: Random, index: int) -> None:
        # Keep the first cold race fixed. Vary both set and tag later.
        address = TAGGED if index == 0 else TAGGED + 128 * rng.randrange(256)
        self.words.extend(op.word for op in atomics.set_address(10, address))
        # Make all four granules valid capabilities, then alternate between
        # cold wrong-path misses and probes of a modified copy in L1D.
        for off in (0, 16, 32, 48):
            self.words.append((enc_s(8, 10, 2, off) & ~127) | 0x7B)  # SY
        self.words.append(FENCE)
        for off in (0, 16, 32, 48):
            self._ly(10, off, (1 << 128) | (ROOT_META << 64))
        if index % 2 == 0:
            self.words.append(cmo.cbo("cbo.flush", 10).word)

        # Read-modify-write data left by the preceding round. Flush or clean
        # to exercise AXI B, then publish fresh stores with a single fence.
        operand = rng.randrange(1, 2048)
        self.words.append(enc_i(operand, 0, 0, 5))
        old = word(self.image, 0)
        values = {"amoadd": old + operand, "amoxor": old ^ operand, "amoswap": operand}
        op = rng.choice(list(values))
        self._read(atomics.amo(op, 6, 5, 11, 8).word, Load(6, old))
        self.image[:8] = (values[op] & MASK64).to_bytes(8, "little")
        self._read(enc_i_load(0, 11, 3, 6), Load(6, word(self.image, 0)))
        self.words.append(cmo.cbo(rng.choice(("cbo.flush", "cbo.clean")), 11).word)
        # A burst of at least 16 stores trains the route predictor to
        # gather the following store in the four-entry write buffer.
        for _ in range(rng.randrange(16, 21)):
            size = rng.randrange(4)
            self._store(
                rng.randrange(0, 64, 1 << size), size, rng.randrange(-2048, 2048)
            )
        self._store(56, 3, rng.randrange(-2048, 0))
        self._store(24, 3, index + 1)
        fence = self.pc
        self.words.append(FENCE)
        published = bytes(self.image)
        taken = index == 0 or (index > 1 and bool(rng.getrandbits(1)))
        while self.pc % 64:
            self.words.append(enc_i(0, 0, 0, 0))
        self._pop(0, int(taken))

        # Keep the first two single-granule writes in the address fields:
        # the untouched metadata would remain legal even with a stale tag.
        masks = (1, 1 << 23, FULL, (1 << 31) | (1 << 32), (1 << 15) | (1 << 16))
        mask = (
            masks[index]
            if index < len(masks)
            else rng.choice((FULL, 1 << rng.randrange(32), rng.getrandbits(64) | 1))
        )
        spec = Write(address, rng.randbytes(64), mask, ROOT * 4)
        self._dependent_base()
        self.words += [enc_r(1, 9, 14, 5, 19), enc_i(1, 19, 7, 19)]  # DIVU, ANDI
        # Fit both paths in a single instruction line while DIVU is busy.
        self.words.append(atomics.branch("bne", 19, 0, 16).word)
        event = len(self.pops)
        offset = rng.choice([i for i in range(0, 32, 8) if mask >> i & 0xFF])
        for path in (0, 1):
            if path == taken:
                self._race(spec, event, offset, 13)
                self._pop(8 + 8 * path)
            else:
                self.skipped.update((self.pc, self.pc + 4))
                # The wrong path reads either the overwritten doubleword
                # or a neighbor in the same sector.
                other = offset ^ rng.choice((0, 8))
                self.words += [
                    enc_i_load(other - 1, 13, 3, 7),
                    enc_i_load(8 + 8 * path, 12, 3, 14),
                ]
            if not path:
                self.words.append(atomics.jal(0, 12).word)

        # The device withholds its register reply until the DMA write
        # completes. Read through a data dependency before any L0 flush.
        self._dependent_base()
        for off in range(0, 64, 8):
            self._read(enc_i_load(off - 1, 13, 3, 7), Load(7, word(spec.after, off)))
        self.words.append(FENCE)
        for off in (0, 16, 32, 48):
            self._ly(10, off, spec.capability(off))

        # A disjoint partial DMA write meets a store in the write buffer.
        size = rng.randrange(4)
        off = rng.randrange(0, 32, 1 << size)
        self._store(off, size, rng.randrange(-2048, 2048))
        allowed = SECTOR ^ (((1 << (1 << size)) - 1) << off)
        mask = (rng.getrandbits(32) & allowed) or allowed
        buffered = Write(PUBLISH, rng.randbytes(64), mask, bytes(self.image))
        for _ in range(rng.randrange(2, 6)):
            self._race(buffered, len(self.pops), rng.randrange(0, 32, 8), 11)
        self._pop(24)
        self.words.append(FENCE)
        self.image[:] = buffered.after
        for off in range(0, 64, 8):
            self._read(enc_i_load(off, 11, 3, 7), Load(7, word(self.image, off)))
        # Scalar stores and DMA cannot synthesize a tag on this line.
        for off in (0, 16, 32, 48):
            self._ly(11, off, int.from_bytes(self.image[off : off + 16], "little"))
        self.words.append(FENCE)
        self.rounds.append(Round(fence, published, spec, buffered, taken))
