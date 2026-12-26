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

"""Scalar reference for the tagged direction predictor (tage_predictor).

The RTL looks up two words at a time and carries the results through the fetch
queue and the FTQ. This model looks up one instruction start, straight from its
PC, so a check compares what reached an instruction with what a predictor that
knew only that instruction would have said.
"""

from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from cocotb_tests.cpu_structs import TAGE_INDEX_BITS, TAGE_TABLES, TAGE_TAG_BITS

TABLE_HIST_BITS = (6, 18, 54, 128)  # riscv_pkg::TageHist1Bits to TageHist4Bits
WORD_BITS = 2 * TAGE_INDEX_BITS + 1  # word-address bits [20:2]
WORD_MASK = (1 << WORD_BITS) - 1
INDEX_MASK = (1 << TAGE_INDEX_BITS) - 1
TAG_MASK = (1 << TAGE_TAG_BITS) - 1
TABLES = range(1, TAGE_TABLES + 1)

CTR_WEAK_TAKEN = 4
CTR_WEAK_NOT_TAKEN = 3
CTR_MAX = 7
USEFUL_MAX = 3
USE_ALT_BITS = 4
USE_ALT_IDX_BITS = 4
USE_ALT_ENTRIES = 1 << USE_ALT_IDX_BITS
USE_ALT_IDX_MASK = USE_ALT_ENTRIES - 1
USE_ALT_MAX = (1 << (USE_ALT_BITS - 1)) - 1
USE_ALT_MIN = -(1 << (USE_ALT_BITS - 1))

Lookup = dict[str, int | bool]


class Row(NamedTuple):
    """One table entry, most significant field first."""

    valid: int
    tag: int
    ctr: int
    useful: int

    def pack(self) -> int:
        """Return the stored bits."""
        return (
            (self.valid << (TAGE_TAG_BITS + 5))
            | (self.tag << 5)
            | (self.ctr << 2)
            | self.useful
        )

    @classmethod
    def unpack(cls, bits: int) -> "Row":
        """Split stored bits into fields."""
        return cls(
            (bits >> (TAGE_TAG_BITS + 5)) & 1,
            (bits >> 5) & TAG_MASK,
            (bits >> 2) & CTR_MAX,
            bits & USEFUL_MAX,
        )


def fold(hist: int, width: int) -> int:
    """XOR-fold the history into width bits (bit b lands on b % width)."""
    folded = 0
    while hist:
        folded ^= hist & ((1 << width) - 1)
        hist >>= width
    return folded


def pc_word(pc: int) -> int:
    """Return the word-address bits [20:2] the predictor hashes."""
    return (pc >> 2) & WORD_MASK


def hash_index(word: int, hist: int) -> int:
    """Model hash_index: PC[11:3] ^ PC[20:12] ^ folded history."""
    return (
        (word >> 1) ^ (word >> (1 + TAGE_INDEX_BITS)) ^ fold(hist, TAGE_INDEX_BITS)
    ) & INDEX_MASK


def hash_tag(word: int, hist: int) -> int:
    """Model hash_tag: PC[11:2] ^ fold10 ^ (fold9 << 1)."""
    folded = fold(hist, TAGE_TAG_BITS) ^ (fold(hist, TAGE_TAG_BITS - 1) << 1)
    return (word ^ folded) & TAG_MASK


def word_keys(word: int, hist: int) -> Lookup:
    """Return the indices and tags the predictor computes for a word."""
    keys: Lookup = {}
    for n, bits in enumerate(TABLE_HIST_BITS, start=1):
        table_hist = hist & ((1 << bits) - 1)
        keys[f"index{n}"] = hash_index(word, table_hist)
        keys[f"tag{n}"] = hash_tag(word, table_hist)
    return keys


class ScalarTage:
    """The predictor's tables, looked up and trained one instruction at a time.

    read_row(copy, table, bank, index) returns the stored bits of a row the
    model has not used yet. The two copies, "lookup" and "train", can power up
    different.

    The RTL writes a training one clock after its request, and a lookup
    captured on either edge reads the old rows. For each clock edge, call
    lookup() for what the edge captures, then land() for the write of the
    previous request, then train() for the request the edge captures.
    """

    def __init__(
        self,
        halfword_key: bool,
        read_row: Callable[[str, int, int, int], int],
        *,
        alloc_max: int = 2,
        update_alt_on_weak: bool = True,
        use_alt_on_na: bool = True,
        read_use_alt: Callable[[int], int] | None = None,
    ) -> None:
        """Start with every row still to be read."""
        self.halfword_key = halfword_key
        self.alloc_max = alloc_max
        self.update_alt_on_weak = update_alt_on_weak
        self.use_alt_on_na = use_alt_on_na
        self._read_row = read_row
        self._read_use_alt = read_use_alt
        self.rows: dict[tuple[str, int, int, int], Row] = {}
        self.use_alt: dict[int, int] = {}
        self._landing: dict[tuple[int, int, int], Row] = {}
        # The tables the last training allocated entries in (shortest first),
        # and the shortest of them if any allocated.
        self.allocated_tables: tuple[int, ...] = ()
        self.allocated: int | None = None
        # Whether the last lookup overrode a weak provider with alt_tagged_taken.
        self.last_used_alt: bool = False

    def use_alt_counter(self, idx: int) -> int:
        """Return signed use_alt_on_na counter in [-8, +7], reading on first use."""
        if idx not in self.use_alt:
            if self._read_use_alt is None:
                self.use_alt[idx] = 0
            else:
                raw = self._read_use_alt(idx) & ((1 << USE_ALT_BITS) - 1)
                self.use_alt[idx] = (
                    raw - (1 << USE_ALT_BITS) if raw > USE_ALT_MAX else raw
                )
        return self.use_alt[idx]

    def row(self, copy: str, table: int, bank: int, index: int) -> Row:
        """Return a row, reading it on first use."""
        key = (copy, table, bank, index)
        if key not in self.rows:
            self.rows[key] = Row.unpack(self._read_row(*key))
        return self.rows[key]

    def lookup(self, pc: int, hist: int) -> Lookup:
        """Look up the instruction that starts at pc, as saved for training."""
        result = word_keys(pc_word(pc), hist)
        bank = pc_word(pc) & 1
        matches: list[tuple[bool, bool]] = []
        for n in TABLES:
            if self.halfword_key and pc & 2:
                result[f"tag{n}"] ^= 1
            row = self.row("lookup", n, bank, int(result[f"index{n}"]))
            result[f"hit{n}"] = bool(row.valid) and row.tag == result[f"tag{n}"]
            if result[f"hit{n}"]:
                weak_u0 = row.useful == 0 and row.ctr in (
                    CTR_WEAK_NOT_TAKEN,
                    CTR_WEAK_TAKEN,
                )
                matches.append((row.ctr > CTR_WEAK_NOT_TAKEN, weak_u0))
        # The longest match provides, and the next shorter one is the alternate.
        raw_taken = matches[-1][0] if matches else False
        prov_weak_u0 = matches[-1][1] if matches else False
        alt_tagged = len(matches) > 1
        alt_tagged_taken = matches[-2][0] if alt_tagged else False
        use_alt_idx = int(result["tag1"]) & USE_ALT_IDX_MASK
        override = (
            self.use_alt_on_na
            and prov_weak_u0
            and alt_tagged
            and self.use_alt_counter(use_alt_idx) >= 0
        )
        self.last_used_alt = override and (alt_tagged_taken != raw_taken)
        result["taken"] = alt_tagged_taken if override else raw_taken
        result["alt_tagged"] = alt_tagged
        result["alt_tagged_taken"] = alt_tagged_taken
        return result

    def train(
        self,
        saved: Mapping[str, int | bool],
        bank: int,
        *,
        taken: bool,
        mispredicted: bool,
        alt_taken: bool,
    ) -> dict[int, Row]:
        """Train with a saved lookup; return the row written in each table.

        The next training sees the rows at once, and lookups see them after
        land(). allocated_tables names the tables that got new entries, and
        allocated holds the shortest of them or None.
        """
        self.allocated_tables = ()
        self.allocated = None
        rows = {n: self.row("train", n, bank, int(saved[f"index{n}"])) for n in TABLES}
        written: dict[int, Row] = {}
        hits = [n for n in TABLES if saved[f"hit{n}"]]
        provider = hits[-1] if hits else 0
        alt = hits[-2] if len(hits) > 1 else 0
        prov_weak_u0 = False
        prov_owned = False
        prov_ctr_taken = False
        if provider:
            row = rows[provider]
            if row.valid and row.tag == saved[f"tag{provider}"]:
                prov_owned = True
                prov_ctr_taken = row.ctr > CTR_WEAK_NOT_TAKEN
                prov_weak_u0 = row.useful == 0 and row.ctr in (
                    CTR_WEAK_NOT_TAKEN,
                    CTR_WEAK_TAKEN,
                )
        raw_prov_taken = (
            prov_ctr_taken
            if (
                self.use_alt_on_na
                and prov_owned
                and bool(saved["alt_tagged"])
                and (bool(saved["taken"]) == alt_taken)
            )
            else bool(saved["taken"])
        )
        useful_update = raw_prov_taken != alt_taken
        useful_value = raw_prov_taken == taken
        if (
            self.use_alt_on_na
            and prov_weak_u0
            and bool(saved["alt_tagged"])
            and useful_update
        ):
            use_alt_idx = int(saved["tag1"]) & USE_ALT_IDX_MASK
            cur_u = self.use_alt_counter(use_alt_idx)
            if not useful_value:
                self.use_alt[use_alt_idx] = min(cur_u + 1, USE_ALT_MAX)
            else:
                self.use_alt[use_alt_idx] = max(cur_u - 1, USE_ALT_MIN)
        if provider:
            row = rows[provider]
            if prov_owned:
                ctr = min(row.ctr + 1, CTR_MAX) if taken else max(row.ctr - 1, 0)
                useful = row.useful
                if useful_update:
                    if useful_value:
                        useful = min(useful + 1, USEFUL_MAX)
                    else:
                        useful = max(useful - 1, 0)
                row = row._replace(ctr=ctr, useful=useful)
            # A provider that lost its entry writes the entry back as read.
            written[provider] = row
        if self.update_alt_on_weak and alt and prov_weak_u0:
            alt_row = rows[alt]
            if alt_row.valid and alt_row.tag == saved[f"tag{alt}"]:
                ctr = (
                    min(alt_row.ctr + 1, CTR_MAX) if taken else max(alt_row.ctr - 1, 0)
                )
                written[alt] = alt_row._replace(ctr=ctr)
        if mispredicted:
            longer = range(provider + 1, TAGE_TABLES + 1)
            allocated: list[int] = []
            for n in longer:
                if len(allocated) >= self.alloc_max:
                    break
                row = rows[n]
                owned = row.valid and row.tag == saved[f"tag{n}"]
                if not owned and not row.useful:
                    written[n] = Row(
                        1,
                        int(saved[f"tag{n}"]),
                        CTR_WEAK_TAKEN if taken else CTR_WEAK_NOT_TAKEN,
                        0,
                    )
                    allocated.append(n)
            if allocated:
                self.allocated_tables = tuple(allocated)
                self.allocated = allocated[0]
            else:
                for n in longer:
                    if rows[n].useful:
                        written[n] = rows[n]._replace(useful=rows[n].useful - 1)
        for n, row in written.items():
            index = int(saved[f"index{n}"])
            self.rows["train", n, bank, index] = row
            self._landing[n, bank, index] = row
        return written

    def land(self) -> None:
        """Let lookups see the rows the trainings so far have written."""
        for key, row in self._landing.items():
            self.rows["lookup", *key] = row
        self._landing.clear()


def predictor_row_reader(predictor: Any) -> Callable[[str, int, int, int], int]:
    """Return a read_row for a tage_predictor instance."""

    def read_row(copy: str, table: int, bank: int, index: int) -> int:
        storage = predictor.gen_bank[bank].gen_table[table - 1]
        ram = getattr(storage, f"u_{copy}_copy").ram
        return int(ram[index].value)

    return read_row


def predictor_use_alt_reader(predictor: Any) -> Callable[[int], int]:
    """Return a read_use_alt for a tage_predictor instance."""

    def read_use_alt(idx: int) -> int:
        if not int(predictor.USE_ALT_ON_NA.value):
            return 0
        packed = int(predictor.use_alt_on_na_q.value)
        return (packed >> (idx * USE_ALT_BITS)) & ((1 << USE_ALT_BITS) - 1)

    return read_use_alt
