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

"""A memory-order checker for recorded executions of two or more harts.

The checker reads one RVFI instruction stream per hart and one memory event log, and
decides whether the recorded execution is one that RVWMO allows.  It needs no
reference model and no knowledge of the program: the instruction streams give
program order, dependencies and register results, and the event log gives the order
in which stores became visible.  ``hw/sim/frost_smp_trace.sv`` writes the event log.

From those it builds the relations of the memory model:

* ``co``, the coherence order of each byte, from the version number that every
  visible store carries;
* ``rf``, the store that each load read, by finding the versions that hold the
  loaded value and that the hart may still observe;
* ``fr``, from each load to the stores that overwrote what it read;
* preserved program order: the thirteen rules of the RVWMO chapter, the overlapping
  address rule of the cache-block chapter, ``fence.i`` with instruction fetches and
  ``sfence.vma`` with page walks.

It then checks the axioms.  Load value and coherence are checked access by access,
atomicity for each AMO and each LR/SC pair, progress by finding every store in the
log, and the global memory order by looking for a cycle in the union of the
relations.  A failure names the axiom and gives a cycle, a shortest one except in
very large traces, or the store that breaks it.

An RVFI record without a byte mask does not give the address of its access.  If the
stream has not written the base register either, the checker looks for a value that
the register can have held when the stream began.  It accepts a trace if the
execution is allowed with some values.  With address translation the records have
physical addresses, which share only the place in a page with the registers.  The
checker then looks for the page of an access without a mask in the same way.  All
accesses through one value of a register have the same place of their base in a page.

With ``--incomplete`` the log may end before every store is visible.  The checker then
places each store and cache-block operation that the log lacks after every logged one,
so it rejects a log in which a later store had to follow one of them.  By default the
command treats missing ``cbo.inval`` operations as flushes.  Only ``--raw-inval`` lets
them restore older data.  Python callers checking CPU traces should use
``Options(inval_as_flush=True)``. The missing operations must admit an order in which
each AMO reads the value then present and writes its result.  Even where the trace
does not show what an AMO wrote, that is one value for all that read it.  The order
must also agree with the loads that read one of the stores and with each LR/SC pair.

Load values that more than one version could supply leave a load ambiguous.  The
checker leaves out the versions that the hart's other accesses to a byte rule out, and
for an LR those that another hart's store replaced before the SC.  It then applies only
the orderings that all the others share, so it never rejects an allowed execution, and
counts the load in its report.
"""

from __future__ import annotations

import argparse
import functools
import heapq
import itertools
import json
import math
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Hashable, Iterable, Iterator
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeGuard

SCHEMA = 1
SECTOR_BYTES = 32
BLOCK_BYTES = 64
PAGE_BYTES = 4096
# The pages of a 64-bit address space.  The first one follows the last one.
PAGES = 1 << 52
# The hart number of an agent that is not a hart.
NO_HART = -1
# The most states that a search for an order of the missing stores may visit, the most
# checks that the search for the registers' first values may make, and the number of
# violations in each of those for which it looks for a value that mends them.
_STATES = 1 << 16
_CHECKS = 1 << 12
_MENDED = 64

# Every event has a dense number, a time and a kind.  These are the other fields that
# each kind must have, and those that it may have.  Byte i of ``data`` belongs to
# address ``addr`` + i and counts when bit i of ``mask`` is set.  The home's open
# event gives the bytes of its lines, 32 or 64, which a log with a cache-block
# operation needs.  cbo.clean, cbo.flush and cbo.inval have one event for each home
# line of their block, and cbo.zero a store for each 32-byte half.  An open event
# with ``store_wbuf`` marks a core with a store write buffer, whose stores cannot be
# matched to instructions.
EVENT_FIELDS: dict[str, tuple[str, str]] = {
    "open": ("schema site hart", "line_bytes store_wbuf"),
    "init": ("addr mask data", ""),
    "load": ("hart op addr mask data t0 v0 v1", "tag order"),
    "store": ("hart op addr mask data t0 ver", "tag order"),
    "amo": ("hart addr mask old data t0 ver", "tag order"),
    "sc": ("hart ok addr mask data t0 ver", "tag order"),
    "cmo": ("hart op addr t0", "order"),
    "read": ("hart src addr mask data t0 v0 v1", "order"),
    "write": ("hart src addr mask data t0 ver", "order"),
}
EVENT_NAMES = {
    "op": {
        "load": ("load", "lr"),
        "store": ("store", "zero"),
        "cmo": ("clean", "flush", "inval"),
    },
    "src": {
        "read": ("dma", "vmu", "ma", "if", "ptw"),
        "write": ("dma", "vmu", "ma"),
    },
}
RVFI_FIELDS = "order insn pc_rdata rd_addr rd_wdata mem_addr mem_wmask mem_wdata"
# The RVFI fields that have less than 64 bits.
RVFI_BITS = {"insn": 32, "rd_addr": 5}
# The fields of an RVFI record or an event that may be true or false.
FLAGS = frozenset(("trap", "ok"))


class TraceError(ValueError):
    """A trace file is malformed or incomplete."""


# -- Trace records -------------------------------------------------------------


@dataclass(frozen=True)
class Retired:
    """One retired instruction, from an RVFI record."""

    hart: int
    order: int
    insn: int
    pc: int
    rd: int
    rd_value: int
    address: int
    write_mask: int
    write_data: int
    read_mask: int = 0
    trap: bool = False
    # Reorder-buffer tag and retirement time.  The tag tells identical stores apart,
    # and with both a load can be matched to its sample in the event log.
    tag: int | None = None
    time: int | None = None


@dataclass(frozen=True)
class Event:
    """One entry of the memory event log."""

    n: int
    t: int
    ev: str
    hart: int = NO_HART
    op: str = ""
    src: str = ""
    addr: int = 0
    mask: int = 0
    data: int = 0
    old: int = 0
    t0: int = 0
    v0: int = 0
    v1: int = 0
    ver: int = 0
    ok: int = 1
    tag: int | None = None
    order: int | None = None
    site: str = ""
    line_bytes: int = 0
    store_wbuf: int = 0

    @property
    def bytes(self) -> dict[int, int]:
        """Return the accessed bytes by address."""
        return _bytes(self.addr, self.mask, self.data)


def _bytes(address: int, mask: int, data: int) -> dict[int, int]:
    return {
        address + i: data >> 8 * i & 0xFF
        for i in range(mask.bit_length())
        if mask >> i & 1
    }


def _objects(lines: Iterable[str], what: str) -> Iterable[tuple[str, dict[str, Any]]]:
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        where = f"{what} line {number}"
        try:
            record = json.loads(line)
        except (ValueError, RecursionError) as error:
            # Not JSON, or JSON with a number too long or values nested too deeply.
            raise TraceError(f"{where}: {error}") from error
        if not isinstance(record, dict):
            raise TraceError(f"{where}: expected a JSON object")
        yield where, record


def _number(where: str, record: dict[str, Any], name: str) -> int:
    value = number = record[name]
    if isinstance(value, str):
        try:
            number = int(value, 0)
        except ValueError:
            pass
    # Python takes true and false for the integers 1 and 0.
    if not isinstance(number, int) or isinstance(number, bool) and name not in FLAGS:
        raise TraceError(f"{where}: {name} is not an integer: {value!r}")
    if number < (NO_HART if name == "hart" else 0):
        raise TraceError(f"{where}: {name} is negative: {value}")
    return int(number)


def read_rvfi(lines: Iterable[str], hart: int) -> list[Retired]:
    """Read a hart's instruction stream: one RVFI record per line."""
    stream: list[Retired] = []
    for where, record in _objects(lines, f"hart {hart} RVFI"):
        missing = [name for name in RVFI_FIELDS.split() if name not in record]
        if missing:
            raise TraceError(f"{where}: missing {', '.join(missing)}")
        named = {n: _number(where, record, n) for n in RVFI_FIELDS.split()}
        for name in ("hart", "trap", "mem_rmask", "tag", "t"):
            if name in record:
                named[name] = _number(where, record, name)
        for name, value in named.items():
            if name != "hart" and value >> RVFI_BITS.get(name, 64):
                raise TraceError(f"{where}: {name} is too large: {value:#x}")
        if named.get("hart", hart) != hart:
            raise TraceError(f"{where}: the record belongs to hart {named['hart']}")
        if stream and named["order"] != stream[-1].order + 1:
            raise TraceError(
                f"{where}: order {named['order']} follows {stream[-1].order}"
            )
        stream.append(
            Retired(
                hart,
                named["order"],
                named["insn"],
                named["pc_rdata"],
                named["rd_addr"],
                named["rd_wdata"],
                named["mem_addr"],
                named["mem_wmask"],
                named["mem_wdata"],
                named.get("mem_rmask", 0),
                bool(named.get("trap", 0)),
                named.get("tag"),
                named.get("t"),
            )
        )
    return stream


def read_events(lines: Iterable[str]) -> list[Event]:
    """Read a memory event log: one event per line, in any order."""
    events: list[Event] = []
    for where, record in _objects(lines, "event log"):
        kind = record.get("ev")
        if not isinstance(kind, str) or kind not in EVENT_FIELDS:
            raise TraceError(f"{where}: unknown event {kind!r}")
        required, optional = (set(names.split()) for names in EVENT_FIELDS[kind])
        required |= {"n", "t", "ev"}
        missing = sorted(required - set(record))
        unknown = sorted(set(record) - required - optional)
        if missing or unknown:
            raise TraceError(
                f"{where}: {kind} is missing {missing} and has unknown {unknown}"
            )
        fields: dict[str, Any] = {"ev": kind}
        for name in record:
            if name in EVENT_NAMES:
                if record[name] not in EVENT_NAMES[name][kind]:
                    raise TraceError(f"{where}: unknown {name} {record[name]!r}")
                fields[name] = record[name]
            elif name == "site":
                fields[name] = str(record[name])
            elif name not in ("ev", "schema"):
                fields[name] = number = _number(where, record, name)
                if name not in ("mask", "data", "old") and number.bit_length() > 64:
                    raise TraceError(f"{where}: {name} is too large: {number:#x}")
        if kind == "open" and _number(where, record, "schema") != SCHEMA:
            raise TraceError(f"{where}: schema {record['schema']}, not {SCHEMA}")
        is_dma = fields.get("src") == "dma"
        if kind not in ("open", "init") and (fields["hart"] == NO_HART) != is_dma:
            raise TraceError(f"{where}: hart {NO_HART} is for DMA and only for DMA")
        if fields.get("mask") == 0:
            raise TraceError(f"{where}: {kind} has no byte")
        for name, values in (("line_bytes", (32, 64)), ("store_wbuf", (0, 1))):
            if name not in fields:
                continue
            if fields["hart"] != NO_HART or fields[name] not in values:
                raise TraceError(
                    f"{where}: {name} is {values[0]} or {values[1]} in an open event"
                    f" of hart {NO_HART}"
                )
        event = Event(**fields)
        sectors = {address // SECTOR_BYTES for address in event.bytes}
        if kind != "init" and len(sectors) > 1:
            raise TraceError(f"{where}: the access crosses a sector")
        if kind == "cmo" and event.addr % SECTOR_BYTES:
            raise TraceError(f"{where}: {event.addr:#x} is not the start of a line")
        events.append(event)
    events.sort(key=lambda event: event.n)
    sites: set[str] = set()
    hart_sites: dict[int, str] = {}
    for expected, event in enumerate(events, start=events[0].n if events else 0):
        if event.n != expected:
            raise TraceError(f"event log: event {expected} is missing or repeated")
        if event.ev != "open":
            continue
        if event.site in sites:
            raise TraceError(
                f"event {event.n}: {event.site} left reset again; a log has one run"
            )
        sites.add(event.site)
        if event.hart == NO_HART:
            continue
        if event.hart in hart_sites:
            raise TraceError(
                f"event {event.n}: {event.site} and {hart_sites[event.hart]} "
                f"both trace hart {event.hart}"
            )
        hart_sites[event.hart] = event.site
    return events


# -- Instruction decoding ------------------------------------------------------

# Register numbers 32 to 63 are the floating-point registers.
FP = 32

AMO_NAMES = {
    0x00: "amoadd",
    0x01: "amoswap",
    0x04: "amoxor",
    0x08: "amoor",
    0x0C: "amoand",
    0x10: "amomin",
    0x14: "amomax",
    0x18: "amominu",
    0x1C: "amomaxu",
}


@dataclass(frozen=True)
class Decoded:
    """What the checker needs to know about one instruction."""

    name: str
    # load, store, amo, lr, sc, zero, cmo, fence, fence.i, sfence.vma, branch, alu,
    # vsetvl, vload, vstore, or other.
    kind: str = "other"
    # The register written, and those that a result, branch or address depends on.
    rd: int = 0
    sources: tuple[int, ...] = ()
    base: int = 0
    value: int = 0
    imm: int = 0
    size: int = 0
    signed: bool = True
    aq: bool = False
    rl: bool = False
    pred: str = ""
    succ: str = ""


def _signed(value: int, bits: int) -> int:
    return value - (value >> (bits - 1) << bits)


def _compressed(word: int) -> Decoded:
    """Decode a 16-bit instruction."""

    def bits(high: int, low: int) -> int:
        return word >> low & ((1 << (high - low + 1)) - 1)

    quadrant, funct3 = word & 3, bits(15, 13)
    rd, rs2 = bits(11, 7), bits(6, 2)
    first, second = bits(9, 7) + 8, bits(4, 2) + 8
    word_offset = bits(5, 5) << 6 | bits(12, 10) << 3 | bits(6, 6) << 2
    dword_offset = bits(6, 5) << 6 | bits(12, 10) << 3
    match quadrant, funct3:
        case 0, 0 if word:
            return Decoded("c.addi4spn", "alu", rd=second, sources=(2,))
        case 0, 1:
            return Decoded(
                "c.fld", "load", FP + second, base=first, imm=dword_offset, size=8
            )
        case 0, 2:
            return Decoded("c.lw", "load", second, base=first, imm=word_offset, size=4)
        case 0, 3:
            return Decoded("c.ld", "load", second, base=first, imm=dword_offset, size=8)
        case 0, 4:
            byte, half = bits(5, 5) << 1 | bits(6, 6), bits(5, 5) << 1
            match bits(12, 10):
                case 0:
                    return Decoded(
                        "c.lbu", "load", second, (), first, 0, byte, 1, signed=False
                    )
                case 1:
                    signed = bool(bits(6, 6))
                    name = "c.lh" if signed else "c.lhu"
                    return Decoded(name, "load", second, (), first, 0, half, 2, signed)
                case 2:
                    return Decoded("c.sb", "store", 0, (), first, second, byte, 1)
                case 3:
                    return Decoded("c.sh", "store", 0, (), first, second, half, 2)
        case 0, 5:
            return Decoded("c.fsd", "store", 0, (), first, FP + second, dword_offset, 8)
        case 0, 6:
            return Decoded("c.sw", "store", 0, (), first, second, word_offset, 4)
        case 0, 7:
            return Decoded("c.sd", "store", 0, (), first, second, dword_offset, 8)
        case 1, (0 | 1):
            return Decoded("c.addi", "alu", rd, (rd,))
        case 1, 2:
            return Decoded("c.li", "alu", rd)
        case 1, 3:
            return Decoded("c.lui", "alu", rd, (2,) if rd == 2 else ())
        case 1, 4:
            pair = (first, second) if bits(11, 10) == 3 else (first,)
            return Decoded("c.alu", "alu", first, pair)
        case 1, (6 | 7):
            return Decoded("c.branch", "branch", sources=(first,))
        case 2, 0:
            return Decoded("c.slli", "alu", rd, (rd,))
        case 2, (1 | 3):
            offset = bits(4, 2) << 6 | bits(12, 12) << 5 | bits(6, 5) << 3
            name, target = ("c.fldsp", FP + rd) if funct3 == 1 else ("c.ldsp", rd)
            return Decoded(name, "load", target, base=2, imm=offset, size=8)
        case 2, 2:
            offset = bits(3, 2) << 6 | bits(12, 12) << 5 | bits(6, 4) << 2
            return Decoded("c.lwsp", "load", rd, base=2, imm=offset, size=4)
        case 2, 4:
            if rs2:
                pair = (rd, rs2) if bits(12, 12) else (rs2,)
                return Decoded("c.add" if bits(12, 12) else "c.mv", "alu", rd, pair)
            if rd:
                return Decoded("c.jr", "branch", bits(12, 12), (rd,))
        case 2, (5 | 7):
            offset = bits(9, 7) << 6 | bits(12, 10) << 3
            name, source = ("c.fsdsp", FP + rs2) if funct3 == 5 else ("c.sdsp", rs2)
            return Decoded(name, "store", 0, (), 2, source, offset, 8)
        case 2, 6:
            offset = bits(8, 7) << 6 | bits(12, 9) << 2
            return Decoded("c.swsp", "store", 0, (), 2, rs2, offset, 4)
    return Decoded("c.other")


@functools.lru_cache(maxsize=1 << 16)
def decode(word: int) -> Decoded:
    """Decode one RV64GC instruction, with the vector unit-stride accesses.

    >>> decode(0x0083_2283).name, decode(0x0083_2283).imm
    ('lw', 8)
    """
    if word & 3 != 3:
        return _compressed(word & 0xFFFF)
    opcode, rd = word & 0x7F, word >> 7 & 31
    funct3, rs1, rs2 = word >> 12 & 7, word >> 15 & 31, word >> 20 & 31
    top = word >> 20 & 0xFFF
    load_offset = _signed(top, 12)
    store_offset = _signed(top >> 5 << 5 | rd, 12)
    size = 1 << (funct3 & 3)
    letter = "bhwd"[funct3 & 3]
    match opcode:
        case 0x03 if funct3 < 7:
            unsigned = funct3 >= 4
            name = f"l{letter}{'u' if unsigned else ''}"
            return Decoded(
                name, "load", rd, (), rs1, 0, load_offset, size, not unsigned
            )
        case 0x23 if funct3 < 4:
            return Decoded(f"s{letter}", "store", 0, (), rs1, rs2, store_offset, size)
        case 0x07 if funct3 in (1, 2, 3):
            return Decoded(
                f"fl{letter}", "load", FP + rd, (), rs1, 0, load_offset, size
            )
        case 0x27 if funct3 in (1, 2, 3):
            return Decoded(
                f"fs{letter}", "store", 0, (), rs1, FP + rs2, store_offset, size
            )
        case 0x07 | 0x27:
            kind = "vload" if opcode == 0x07 else "vstore"
            element = {0: 1, 5: 2, 6: 4, 7: 8}.get(funct3, 0)
            return Decoded(f"{kind[:2]}e{8 * element}.v", kind, base=rs1, size=element)
        case 0x2F if funct3 in (2, 3):
            function, aq, rl = word >> 27, bool(word >> 26 & 1), bool(word >> 25 & 1)
            if function == 0x02:
                return Decoded(
                    f"lr.{letter}", "lr", rd, (), rs1, 0, 0, size, True, aq, rl
                )
            if function == 0x03:
                return Decoded(
                    f"sc.{letter}", "sc", rd, (), rs1, rs2, 0, size, True, aq, rl
                )
            if function in AMO_NAMES:
                name = f"{AMO_NAMES[function]}.{letter}"
                return Decoded(name, "amo", rd, (), rs1, rs2, 0, size, True, aq, rl)
        case 0x0F if funct3 == 0:
            if top >> 8 == 8:
                return Decoded("fence.tso", "fence", pred="rw", succ="rw")
            pred, succ = (
                "".join(name for i, name in enumerate("iorw") if members & 8 >> i)
                for members in (top >> 4 & 15, top & 15)
            )
            return Decoded("fence", "fence", pred=pred, succ=succ)
        case 0x0F if funct3 == 1:
            return Decoded("fence.i", "fence.i")
        case 0x0F if funct3 == 2 and top in (0, 1, 2, 4):
            name = {0: "cbo.inval", 1: "cbo.clean", 2: "cbo.flush", 4: "cbo.zero"}[top]
            return Decoded(name, "zero" if top == 4 else "cmo", base=rs1)
        case 0x73 if funct3 == 0 and top >> 5 == 0x09:
            return Decoded("sfence.vma", "sfence.vma")
        case 0x13 | 0x1B:
            return Decoded("alu", "alu", rd, (rs1,))
        case 0x33 | 0x3B:
            return Decoded("alu", "alu", rd, (rs1, rs2))
        case 0x37 | 0x17:
            return Decoded("alu", "alu", rd)
        case 0x63:
            return Decoded("branch", "branch", sources=(rs1, rs2))
        case 0x67:
            return Decoded("jalr", "branch", rd, (rs1,))
        case 0x57 if funct3 == 7:
            return Decoded("vsetvl", "vsetvl", rd, (rs1,), value=rs2)
    # The checker follows no dependency through any other instruction.
    return Decoded("other", "other", rd)


def _amo_result(name: str, old: int, operand: int, size: int) -> int:
    """Return what an AMO writes, given what it read."""
    bits = 8 * size
    operand &= (1 << bits) - 1
    pair = (_signed(old, bits), _signed(operand, bits))
    results = {
        "amoadd": old + operand,
        "amoswap": operand,
        "amoxor": old ^ operand,
        "amoor": old | operand,
        "amoand": old & operand,
        "amomin": min(pair),
        "amomax": max(pair),
        "amominu": min(old, operand),
        "amomaxu": max(old, operand),
    }
    return results[name.partition(".")[0]] & ((1 << bits) - 1)


class _VectorLength:
    """The vector length and element width that the last vsetvl left."""

    def __init__(self, register_bits: int) -> None:
        self.register_bits = register_bits
        self.length: int | None = None
        self.width = 0

    def configure(
        self, word: int, held: Callable[[int], int | None], record: Retired
    ) -> None:
        """Follow one vsetvli, vsetivli or vsetvl, given what registers held."""
        rd, rs1, rs2 = word >> 7 & 31, word >> 15 & 31, word >> 20 & 31
        immediate = word >> 30 == 3
        if word >> 31 == 0:
            vtype: int | None = word >> 20 & 0x7FF
        elif immediate:
            vtype = word >> 20 & 0x3FF
        else:
            vtype = held(rs2)
        if vtype is None:
            self.length = None
            return
        group = vtype & 7
        self.width = 8 << (vtype >> 3 & 7)
        eighths = 8 << group if group < 4 else 1 << (group - 5) if group > 4 else 0
        longest = self.register_bits * eighths // 8 // self.width
        wanted = rs1 if immediate else held(rs1)
        if rd:
            self.length = record.rd_value
        elif rs1 or immediate:
            self.length = None if wanted is None else min(wanted, longest)

    def extent(self, word: int, element: int) -> int | None:
        """Return the bytes of an unmasked unit-stride access, or None."""
        addressing, unmasked = word >> 26 & 3, word >> 25 & 1
        variant, fields = word >> 20 & 31, (word >> 29) + 1
        if addressing or not unmasked or not element:
            return None
        if variant == 8:
            return self.register_bits // 8 * fields
        if self.length is None:
            return None
        if variant == 11:
            return (self.length + 7) // 8
        return self.length * element * fields if variant == 0 else None


# -- Results -------------------------------------------------------------------


@dataclass(frozen=True)
class Violation:
    """One broken axiom with its witness."""

    axiom: str
    rule: str
    text: str
    # Each memory operation with the relation that orders it before the next one.  The
    # last relation leads back to the first operation.
    cycle: tuple[tuple[str, str], ...] = ()


@dataclass
class Report:
    """The verdict on one execution."""

    violations: list[Violation] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)

    @property
    def accepted(self) -> bool:
        """Whether the execution satisfies every axiom."""
        return not self.violations

    def text(self) -> str:
        """Return the verdict, its witnesses and the counts as text."""
        lines = ["accepted" if self.accepted else "REJECTED"]
        for violation in self.violations:
            lines.append(f"{violation.axiom} ({violation.rule}): {violation.text}")
        counts = sorted((what, n) for what, n in self.counts.items() if n)
        lines.append(", ".join(f"{n} {what}" for what, n in counts))
        return "\n".join(lines)


@dataclass(frozen=True)
class Options:
    """What the checker assumes about the recorded system."""

    # Treat the logged order of visible stores as part of the global memory order.
    # Without it only the relations that software can observe are used.
    visibility: bool = True
    # An SC must fail after another hart's store to the sector that its LR sampled.
    # Without it only a store to the loaded bytes counts, as for a device's store.
    reserve_sector: bool = True
    # The address range that the event log covers.
    cached: tuple[int, int] = (0x8000_0000, 0x1_0000_0000)
    vector_register_bits: int = 128
    # Every store must be visible by the end of the log.  Without this, a store that
    # is not in the log follows every logged one, and a load that did not retire
    # before the log's last event needs no read.
    complete: bool = True
    # The bytes of a home line, in place of what the log's open events give.
    line_bytes: int | None = None
    # Treat cbo.inval as producing flush events rather than raw invalidates.
    inval_as_flush: bool = False


# -- Memory contents -----------------------------------------------------------

# A byte's value, or the values that it may have, or None if it may have any.
_Value = int | frozenset[int] | None
_ANY = frozenset(range(256))


def _options(value: _Value) -> frozenset[int]:
    """Return the values that a byte may have."""
    if value is None:
        return _ANY
    return value if isinstance(value, frozenset) else frozenset((value,))


def _one_of(options: Iterable[int]) -> _Value:
    """Return a byte that may have some values."""
    found = frozenset(options)
    if len(found) == 1:
        return min(found)
    return None if len(found) == len(_ANY) else found


def _either(values: Iterable[_Value]) -> _Value:
    """Return a byte that is one of some bytes."""
    return _one_of(itertools.chain.from_iterable(map(_options, values)))


@functools.cache
def _byte(known: int, value: int) -> _Value:
    """Return a byte of which some bits are known."""
    return _one_of(byte for byte in _ANY if not (byte ^ value) & known)


def _may_be(known: _Value, wanted: int) -> bool:
    """Whether a byte has, or may have, the wanted value."""
    return known is None or known == wanted or wanted in _options(known)


def _agrees(known: Iterable[_Value], wanted: Iterable[int]) -> bool:
    """Whether every byte has, or may have, the wanted value."""
    return all(_may_be(a, b) for a, b in zip(known, wanted, strict=True))


def _are_known(values: Iterable[_Value]) -> TypeGuard[Collection[int]]:
    """Whether every byte has one value."""
    return all(isinstance(value, int) for value in values)


@dataclass
class _Cell:
    """The values that one byte has held, oldest first, from the initial value.

    A value starts at a stage.  Stage 2v follows store number v to the sector, and
    stage 2v + 1 follows a cache-block invalidate that came before the next store.
    """

    stages: list[int] = field(default_factory=lambda: [0])
    values: list[_Value] = field(default_factory=lambda: [None])
    ops: list[int | None] = field(default_factory=lambda: [None])
    # For the value after an invalidate, the earlier entries that it may repeat.
    choices: dict[int, frozenset[int]] = field(default_factory=dict)
    # For each value, a graph node that precedes every later store to the byte.
    after: list[int] = field(default_factory=list)

    def at(self, stage: int) -> int:
        """Return the index of the value that the byte held at a stage."""
        return bisect_right(self.stages, stage) - 1

    def value(self, index: int) -> _Value:
        """Return what is known about the value at an index."""
        if index in self.choices:
            return _either(self.values[i] for i in self.choices[index])
        return self.values[index]


@dataclass
class _History:
    """The values that one aligned access could return, oldest first."""

    # The first stage of each entry, and each byte's index in its cell.
    starts: list[int]
    index: list[tuple[int, ...]]
    # Entries by value, and the entries with a byte whose value is not known.
    by_value: dict[int, list[int]]
    unknown: list[int]


@functools.lru_cache(maxsize=1 << 12)
def _amo_results(
    name: str, read: tuple[_Value, ...], operand: tuple[_Value, ...]
) -> tuple[tuple[_Value, ...], ...]:
    """Return what an AMO may write, given the bytes that it read and its operand.

    Each result has the values that each byte may have, and every combination of them
    is one that the AMO may write.
    """
    operation, size = name.partition(".")[0], len(read)
    if operation == "amoswap":
        return (operand,)
    pairs = list(zip(read, operand, strict=True))
    if operation in ("amoxor", "amoor", "amoand"):
        # A byte written depends only on that byte of each input.
        return (tuple(_combined(operation, *pair) for pair in pairs),)
    if operation == "amoadd":
        # The bytes depend on each other through the carries.  With an unknown byte in
        # one of the inputs, each byte from there on may have any value.
        first = next(
            (i for i in range(size) if all(None in pair for pair in pairs[i:])), size
        )
        sums: dict[tuple[tuple[_Value, ...], int], None] = {((), 0): None}
        for old, added in pairs[:first]:
            sums = {
                ((*done, byte), carried): None
                for done, carry in sums
                for carried, byte in _sums(old, added, carry)
            }
        unknown = (None,) * (size - first)
        return tuple(dict.fromkeys((*done, *unknown) for done, _ in sums))
    # A minimum or maximum is the input that the highest different byte selects.
    results: list[tuple[_Value, ...]] = []
    same: tuple[_Value, ...] = ()
    for i in reversed(range(size)):
        sign = 0x80 if i == size - 1 and not operation.endswith("u") else 0
        flip = sign if operation.startswith("amomin") else sign ^ 0xFF
        for chosen, other in ((read, operand), (operand, read)):
            limit = max(byte ^ flip for byte in _options(other[i]))
            wins = [byte for byte in _options(chosen[i]) if byte ^ flip < limit]
            if wins:
                results.append((*chosen[:i], _one_of(wins), *same))
        both = _options(read[i]) & _options(operand[i])
        if not both:
            return tuple(dict.fromkeys(results))
        same = (_one_of(both), *same)
    return tuple(dict.fromkeys((*results, same)))


@functools.lru_cache(maxsize=1 << 12)
def _combined(operation: str, old: _Value, operand: _Value) -> _Value:
    """Return the byte that a bitwise AMO may write."""
    if old is None and operand is None:
        return None
    return _one_of(
        _amo_result(operation, a, b, 1)
        for a, b in itertools.product(_options(old), _options(operand))
    )


@functools.lru_cache(maxsize=1 << 12)
def _sums(old: _Value, added: _Value, carry: int) -> tuple[tuple[int, _Value], ...]:
    """Return the sums of two bytes and a carry, by the carry that they give."""
    parts: defaultdict[int, set[int]] = defaultdict(set)
    for a, b in itertools.product(_options(old), _options(added)):
        parts[a + b + carry >> 8].add(a + b + carry & 0xFF)
    return tuple((carried, _one_of(part)) for carried, part in parts.items())


def _amo_can_write(
    name: str, read: Iterable[_Value], operand: Iterable[_Value], written: Iterable[int]
) -> bool:
    """Whether an AMO can have written some bytes, given what is known of its inputs."""
    wanted = tuple(written)
    results = _amo_results(name, tuple(read), tuple(operand))
    return any(_agrees(result, wanted) for result in results)


class _Memory:
    """Every value of every byte, by sector version."""

    def __init__(self) -> None:
        self.cells: defaultdict[int, _Cell] = defaultdict(_Cell)
        self.version: Counter[int] = Counter()
        self.cleaned: dict[int, int] = {}
        self.histories: dict[tuple[int, int], _History] = {}
        # For each byte with entries for what is not in the log, the index of the
        # first.  A byte's entries of one such hart are adjacent, and the harts'
        # entries have no order between them.
        self.deferred: dict[int, int] = {}
        # For a hart and a byte with such entries of its own, the last entry, and those
        # since its last clean or flush.  Of these LOGGED stands for what dirty() gives.
        self.views: dict[tuple[int, int], tuple[int, frozenset[int]]] = {}

    LOGGED = -1

    def logged(self, address: int) -> int:
        """Return how many of a byte's entries the log gave, the initial one too."""
        return self.deferred.get(address, len(self.cells[address].ops))

    def dirty(self, address: int) -> frozenset[int]:
        """Return a byte's logged entries since its last clean or flush.

        An invalidate may leave the value of any of them.
        """
        cell = self.cells[address]
        clean = cell.at(self.cleaned.get(address // SECTOR_BYTES, 0))
        entries = range(clean, self.logged(address))
        return frozenset().union(*(cell.choices.get(i, {i}) for i in entries))

    def _view(self, hart: int, address: int) -> tuple[int, frozenset[int]]:
        logged = self.logged(address) - 1, frozenset((self.LOGGED,))
        return self.views.get((hart, address), logged)

    def _append(self, address: int, value: _Value, op: int) -> int:
        cell = self.cells[address]
        self.deferred.setdefault(address, len(cell.ops))
        cell.stages.append(2 * self.version[address // SECTOR_BYTES])
        cell.values.append(value)
        cell.ops.append(op)
        return len(cell.ops) - 1

    def defer(
        self, hart: int, sector: int, values: Mapping[int, _Value], op: int
    ) -> None:
        """Add a hart's store that is not in the log, after every logged one."""
        self.version[sector] += 1
        for address, value in values.items():
            _, dirty = self._view(hart, address)
            last = self._append(address, value, op)
            self.views[hart, address] = last, dirty | {last}

    def defer_operation(
        self, hart: int, line: range, name: str, op: int
    ) -> dict[int, int]:
        """Follow a hart's cache-block operation that is not in the log.

        Return the index of the entry that an invalidate gives each byte.  It has the
        values that the hart's own stores and the log leave to a later load.
        """
        found: dict[int, int] = {}
        for address in line:
            cell, (last, dirty) = self.cells[address], self._view(hart, address)
            if name != "inval":
                dirty = cell.choices.get(last, frozenset((last,)))
            else:
                if address % SECTOR_BYTES == 0:
                    self.version[address // SECTOR_BYTES] += 1
                found[address] = last = self._append(address, None, op)
                logged = self.dirty(address) if self.LOGGED in dirty else frozenset()
                cell.choices[last] = logged.union(dirty) - {self.LOGGED}
            self.views[hart, address] = last, dirty
        return found

    def write(self, event: Event, op: int) -> None:
        """Add one visible store."""
        sector = event.addr // SECTOR_BYTES
        self.version[sector] += 1
        if event.ver != self.version[sector]:
            raise TraceError(
                f"event {event.n}: version {event.ver} of sector"
                f" {sector * SECTOR_BYTES:#x} follows {self.version[sector] - 1}"
            )
        for address, value in event.bytes.items():
            cell = self.cells[address]
            cell.stages.append(2 * event.ver)
            cell.values.append(value)
            cell.ops.append(op)

    def maintain(self, event: Event, op: int, line_bytes: int) -> dict[int, int]:
        """Follow a cache-block operation on one home line.

        After an invalidate a byte may hold any value since the last clean or flush.
        If an earlier invalidate came before that clean, with no store in between, its
        choices remain: the clean had nothing to write.  The CMO chapter's list of load
        values leaves this case out.  Return the stage of each sector in the line.
        """
        line = event.addr // line_bytes * line_bytes
        stages: dict[int, int] = {}
        for base in range(line, line + line_bytes, SECTOR_BYTES):
            sector = base // SECTOR_BYTES
            stage = 2 * self.version[sector] + 1
            stages[base] = stage
            if event.op != "inval":
                self.cleaned[sector] = stage
                continue
            for address in range(base, base + SECTOR_BYTES):
                cell, end = self.cells[address], len(self.cells[address].stages)
                clean = cell.at(self.cleaned.get(sector, 0))
                if clean != end - 1 and cell.stages[-1] != stage:
                    cell.choices[end] = self.dirty(address)
                    cell.stages.append(stage)
                    cell.values.append(None)
                    cell.ops.append(op)
        return stages

    def history(self, first: int, size: int) -> _History:
        """Return the values of an access that lies in one sector."""
        found = self.histories.get((first, size))
        if found is not None:
            return found
        cells = [self.cells[first + i] for i in range(size)]
        starts = sorted({stage for cell in cells for stage in cell.stages})
        found = _History(starts, [], defaultdict(list), [])
        for row, start in enumerate(starts):
            index = tuple(cell.at(start) for cell in cells)
            found.index.append(index)
            values = [cell.values[i] for cell, i in zip(cells, index, strict=True)]
            if row and _are_known(values):
                found.by_value[_join(values)].append(row)
            else:
                found.unknown.append(row)
        self.histories[first, size] = found
        return found

    def values(self, first: int, index: tuple[int, ...]) -> list[_Value]:
        """Return what is known about each byte of an access."""
        return [self.cells[first + i].value(row) for i, row in enumerate(index)]


# -- The order graph -----------------------------------------------------------


class _Graph:
    """Orderings between memory operations.

    A node without an operation stands for a set of orderings, such as a fence, and
    keeps the number of edges linear in the length of the trace.
    """

    # The search for a shortest cycle starts from at most this many of the operations
    # that are left after the parts without a cycle are removed.
    SEARCHES = 400

    def __init__(self) -> None:
        self.out: list[list[tuple[int, str]]] = []
        self.is_op: list[bool] = []

    def node(self, *, is_op: bool = False) -> int:
        """Add a node."""
        self.out.append([])
        self.is_op.append(is_op)
        return len(self.out) - 1

    def edge(self, a: int | None, b: int | None, label: str = "") -> None:
        """Order a before b, if both exist."""
        if a is not None and b is not None and a != b:
            self.out[a].append((b, label))

    def chain(self, last: int | None, op: int | None, label: str = "") -> int:
        """Return a node that follows both a chain's last node and op."""
        node = self.node()
        self.edge(last, node)
        self.edge(op, node, label)
        return node

    def reached(self, start: int) -> set[int]:
        """Return the nodes that a node comes before."""
        found: set[int] = set()
        todo = [start]
        while todo:
            for target, _ in self.out[todo.pop()]:
                if target not in found:
                    found.add(target)
                    todo.append(target)
        return found

    def between(self, ends: Collection[int]) -> list[int]:
        """Return some operations and those on the paths from one to another."""
        ahead = set(ends).union(*map(self.reached, ends))
        sources: defaultdict[int, list[int]] = defaultdict(list)
        for node in ahead:
            for target, _ in self.out[node]:
                sources[target].append(node)
        found, todo = set(ends), list(ends)
        while todo:
            for source in sources[todo.pop()]:
                if source not in found:
                    found.add(source)
                    todo.append(source)
        return sorted(node for node in found if self.is_op[node])

    def _core(self) -> set[int]:
        """Return the nodes that remain after peeling off acyclic parts."""
        incoming = [0] * len(self.out)
        for edges in self.out:
            for target, _ in edges:
                incoming[target] += 1
        ready = [node for node, count in enumerate(incoming) if not count]
        alive = set(range(len(self.out)))
        while ready:
            node = ready.pop()
            alive.discard(node)
            for target, _ in self.out[node]:
                incoming[target] -= 1
                if not incoming[target]:
                    ready.append(target)
        sources: defaultdict[int, list[int]] = defaultdict(list)
        outgoing: Counter[int] = Counter()
        for node in alive:
            for target, _ in self.out[node]:
                if target in alive:
                    sources[target].append(node)
                    outgoing[node] += 1
        ready = [node for node in alive if not outgoing[node]]
        while ready:
            node = ready.pop()
            alive.discard(node)
            for source in sources[node]:
                outgoing[source] -= 1
                if not outgoing[source]:
                    ready.append(source)
        return alive

    def _shortest(self, start: int, alive: set[int]) -> list[tuple[int, str]] | None:
        """Return the cycle through one operation with the fewest operations."""
        distance = {start: 0}
        came: dict[int, tuple[int, str]] = {}
        queue = deque([start])
        done: set[int] = set()
        while queue:
            node = queue.popleft()
            if node in done:
                continue
            done.add(node)
            for target, label in self.out[node]:
                if target == start:
                    came[start] = (node, label)
                    return self._path(start, came)
                if target not in alive:
                    continue
                cost = distance[node] + self.is_op[target]
                if cost < distance.get(target, cost + 1):
                    distance[target] = cost
                    came[target] = (node, label)
                    if self.is_op[target]:
                        queue.append(target)
                    else:
                        queue.appendleft(target)
        return None

    def _path(
        self, start: int, came: dict[int, tuple[int, str]]
    ) -> list[tuple[int, str]]:
        """Return the operations of a cycle, each with the relation that follows it."""
        path: list[tuple[int, str]] = []
        labels: list[str] = []
        node = start
        while True:
            node, label = came[node]
            if label and label not in labels:
                labels.insert(0, label)
            if self.is_op[node]:
                path.insert(0, (node, "+".join(labels)))
                labels = []
            if node == start:
                return path

    def _on_cycle(self, alive: set[int]) -> int:
        """Return an operation that is on a cycle of the core, which must not be empty.

        Every node of the core has a successor in it, so a walk along successors
        comes back to a node that it has passed.
        """
        passed: dict[int, int] = {}
        node = min(alive)
        while node not in passed:
            passed[node] = len(passed)
            node = next(target for target, _ in self.out[node] if target in alive)
        # A cycle has an edge from a newer node to an older one, and such an edge
        # enters an operation or else leaves one.
        return next(n for n in list(passed)[passed[node] :] if self.is_op[n])

    def cycle(self) -> list[tuple[int, str]] | None:
        """Return a cycle, or None when the orderings are consistent.

        It is a shortest one if at most SEARCHES operations are left in the core.
        Else it is the shortest through the first SEARCHES of them, or through one on
        a cycle where none of those is.
        """
        alive = self._core()
        best: list[tuple[int, str]] | None = None
        for start in sorted(node for node in alive if self.is_op[node])[
            : self.SEARCHES
        ]:
            found = self._shortest(start, alive)
            if found and (best is None or len(found) < len(best)):
                best = found
            if best is not None and len(best) == 1:
                break
        if best is None and alive:
            best = self._shortest(self._on_cycle(alive), alive)
        return best


# What a read may have returned is searched for with its operation, its first byte and
# size, its value, its sample, and for each byte the cell index at the hart's last store
# and the oldest index that the read may return.  A limit is the newest index that is
# left for a byte, with the operation that shows this.
_Index = tuple[int, ...]
_Search = tuple[int, int, int, int | None, Event | None, _Index, _Index]
_Limits = Mapping[int, tuple[int, int]]


class _ProgramOrder:
    """One hart's preserved program order, built as its instructions go by."""

    def __init__(self, graph: _Graph) -> None:
        self.graph = graph
        # Per class of operation (load, store, cache-block operation): a node after
        # every earlier operation, and a node before every later one.
        self.before: dict[str, int | None] = dict.fromkeys("RWC")
        self.after: dict[str, int | None] = dict.fromkeys("RWC")
        # The same for later instruction fetches, page walks and dependent stores.
        self.fetches: int | None = None
        self.walks: int | None = None
        self.stores: int | None = None
        # The last operation with an acquire or release annotation.
        self.annotated: int | None = None
        # What each register's value depends on.
        self.depends: list[int | None] = [None] * 64
        # For each own store, a node after the loads that it depends on.
        self.forwards: dict[int, int] = {}
        # For each byte, its cell index at the hart's last store, and the oldest index
        # that a later load may return with the operation that established it.
        self.own: dict[int, int] = {}
        self.floor: dict[int, tuple[int, int]] = {}
        # Each store, and each load with its first byte, the newest index of each byte
        # that it may have returned, and its search if that is not the only one.
        self.accesses: list[tuple[int, int, _Index, _Search | None]] = []
        # Each SC that succeeded after an LR, with its instruction.
        self.pairs: list[tuple[_Step, int, _Reservation]] = []
        # For each byte that loads with several possible sources returned since the last
        # store to it: the last value, a node after those of these loads that returned
        # it, and one after the loads before them.
        self.returned: dict[int, tuple[int, int | None, int | None]] = {}
        # Cache-block operations and earlier accesses, by block.
        self.maintained: dict[int, int] = {}
        self.accessed: dict[int, int] = {}

    def add(self, op: int, classes: str, ins: Decoded, blocks: Iterable[int]) -> None:
        """Order a memory operation after the earlier ones that must precede it."""
        edge = self.graph.edge
        acquire = ins.aq and (ins.rl or ins.kind != "sc")
        release = ins.rl and (ins.aq or ins.kind != "lr")
        for name in classes:
            edge(self.after[name], op)
        if release:
            for node in self.before.values():
                edge(node, op, "rl")
        if acquire or release:
            edge(self.annotated, op, "aq/rl")
            self.annotated = op
        if classes != "R":
            edge(self.stores, op)
        edge(self.depends[ins.base], op, "addr")
        edge(self.depends[ins.value], op, "data")
        for block in blocks:
            edge(self.maintained.get(block), op, "cbo")
            if "C" in classes:
                edge(self.accessed.get(block), op, "cbo")
                self.maintained[block] = op
            self.accessed[block] = self.graph.chain(self.accessed.get(block), op)
        for name in classes:
            self.before[name] = self.graph.chain(self.before[name], op)
        if acquire:
            for name, node in self.after.items():
                self.after[name] = self.graph.chain(node, op, "aq")

    def stored(self, op: int, ins: Decoded) -> None:
        """Remember what a store depends on, for loads that forward from it."""
        address, data = self.depends[ins.base], self.depends[ins.value]
        if address is not None or data is not None:
            node = self.graph.chain(None, address, "addr")
            self.graph.edge(data, node, "data")
            self.forwards[op] = node

    def later_stores(self, sources: Iterable[int], label: str) -> None:
        """Order what these registers depend on before every later store."""
        for source in sources:
            if self.depends[source] is not None:
                self.stores = self.graph.chain(self.stores, self.depends[source], label)

    def fence(self, ins: Decoded) -> None:
        """Apply a FENCE."""
        pairs = [(ins.pred, ins.succ)]
        label = f"fence {ins.pred},{ins.succ}"
        if ins.name == "fence.tso":
            pairs, label = [("r", "rw"), ("w", "w")], ins.name
        classes = (("R", "r"), ("W", "w"), ("C", "w"))
        for pred, succ in pairs:
            node = self.graph.node()
            for name, letter in classes:
                if letter in pred:
                    self.graph.edge(self.before[name], node, label)
            for name, letter in classes:
                if letter in succ:
                    self.after[name] = self.graph.chain(self.after[name], node)

    def barrier(self, name: str) -> None:
        """Apply a FENCE.I or an SFENCE.VMA.

        A fetch precedes its instruction's accesses, so FENCE.I orders those as well.
        """
        node = self.graph.node()
        for kind in "RW":
            self.graph.edge(self.before[kind], node, name)
        if name == "sfence.vma":
            self.walks = self.graph.chain(self.walks, node)
            return
        self.fetches = self.graph.chain(self.fetches, node)
        for kind in "RW":
            self.after[kind] = self.graph.chain(self.after[kind], node)

    def result(self, register: int, sources: Iterable[int | None]) -> None:
        """Record what a register's new value depends on."""
        nodes = sorted({node for node in sources if node is not None})
        node = nodes[0] if nodes else None
        for other in nodes[1:]:
            node = self.graph.chain(node, other)
        if register:
            self.depends[register] = node


# -- The checker ---------------------------------------------------------------

# What is known of the registers from before the streams began: for a hart and a
# register, the known bits and their value.  A fact is one such entry.
_Known = Mapping[tuple[int, int], tuple[int, int]]
_Fact = tuple[int, int, int, int]
# Accesses through one register, each with what stands for the register, the offset and
# the size, and those that share the register with an access, by hart and what stands
# for its register.
_Accesses = tuple[tuple[int, int, int], ...]
_Shared = Mapping[tuple[int, int], _Accesses]
_ALL = (1 << 64) - 1
_BLOCK = _ALL & -BLOCK_BYTES
# In place of a register, this plus an instruction's order stands for whether an SC
# whose record does not show it has stored.  A number below zero stands for a base
# register as a physical address, as _find_addresses gives it.
_STORED = 64
_SCALAR = frozenset("load store amo lr sc".split())
_ACCESSES = _SCALAR | frozenset("zero cmo vload vstore".split())


@dataclass
class _Op:
    """One memory operation."""

    hart: int
    kind: str
    name: str
    text: str
    event: Event | None = None
    position: int | None = None
    # The bytes that it read, with None for one that the stream does not give.
    loaded: Mapping[int, int | None] = field(default_factory=dict)


@dataclass
class _Step:
    """One retired instruction with the operands of its memory access."""

    record: Retired
    ins: Decoded
    # The register that gives the address, or what stands for it as a physical one.
    base: int = 0
    address: int | None = None
    # The known bits of the register that a store, SC or AMO writes or applies, and
    # their value.
    held: tuple[int, int] = (0, 0)
    extent: int | None = 0

    @property
    def name(self) -> str:
        """Return the hart and the RVFI order of the instruction."""
        return f"{self.record.hart}:{self.record.order}"

    @property
    def operand(self) -> tuple[_Value, ...]:
        """Return the bytes of that register."""
        known, value = (bits.to_bytes(8, "little") for bits in self.held)
        return tuple(map(_byte, known[: self.ins.size], value))

    @property
    def result(self) -> tuple[_Value, ...]:
        """Return the bytes that an AMO read, where its record shows them."""
        record, size = self.record, self.ins.size
        if not record.rd:
            return (None,) * size
        return tuple(record.rd_value.to_bytes(8, "little")[:size])

    @property
    def vague(self) -> bool:
        """Whether this is a vector store whose bytes are not known."""
        return self.ins.kind == "vstore" and None in (self.address, self.extent)


@dataclass
class _Group:
    """Instructions that store to one address, which the stream does not give.

    They have the same operation and the same offset from a register that the stream
    has not written.  An SC that may have failed is on its own if its address is known.
    """

    kind: str
    ins: Decoded
    # The position of the first one.
    first: int
    steps: list[_Step] = field(default_factory=list)

    @functools.cached_property
    def values(self) -> list[_Value]:
        """Return the values that each byte may get."""
        if not self.ins.size:
            return [0] * BLOCK_BYTES
        return [_either(byte) for byte in zip(*map(_stores, self.steps), strict=True)]


@dataclass
class _Part:
    """A store that an instruction was to make visible, some of which has no event."""

    position: int
    step: _Step
    kind: str
    wanted: Mapping[int, _Value]
    lacking: Mapping[int, _Value]


@dataclass
class _Reservation:
    """An LR that no SC has used yet."""

    op: int
    first: int
    size: int
    # The oldest index of each byte that the LR may have read, or nothing if no store
    # explains its value, and its sample.
    oldest: _Index
    sample: Event | None


# The first and the last value that a load may have returned, as cell indices, and the
# search that found them.
_Range = tuple[_Index, _Index]
_Found = tuple[_Index, _Index, _Search]


@dataclass(frozen=True)
class _Written:
    """The byte that a store or an AMO wrote: one value, which may be any of some."""

    # The operation, or None for the initial value.
    op: int | None
    options: frozenset[int]
    # Whether this byte depends on another unknown one or the other way round, but their
    # options do not tell how.  What a read shows of either then also limits the other.
    tied: bool = False


# The byte of a location while the missing stores become visible: a value, what one of
# them wrote, any one of several of these, or None if it may be anything.
_Byte = int | _Written | frozenset[int | _Written] | None
# What a byte holds, and what an invalidate may leave there, which is any value since
# the last clean or flush.  Without an invalidate to come the second is None.
_Held = tuple[_Byte, _Byte]
# The values that some reads show of each byte.
_Reads = Mapping[int, Collection[int]]
# What identifies the stores of one kind to the same bytes.
_Place = tuple[str, tuple[int, ...]]


def _runs(addresses: Iterable[int]) -> list[tuple[int, int]]:
    """Split byte addresses into runs of consecutive bytes."""
    runs: list[tuple[int, int]] = []
    for address in sorted(addresses):
        if runs and runs[-1][0] + runs[-1][1] == address:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((address, 1))
    return runs


def _join(values: Iterable[int]) -> int:
    return int.from_bytes(bytes(values), "little")


def _split(address: int, size: int, value: int | None) -> dict[int, int | None]:
    """Return the bytes of a value by address, or None for each if it is not known."""
    return {
        address + i: None if value is None else value >> 8 * i & 0xFF
        for i in range(size)
    }


def _possible(byte: _Byte) -> frozenset[int | _Written]:
    """Return the values and the unknown bytes of stores that a byte may be."""
    if byte is None:
        return _ANY
    return byte if isinstance(byte, frozenset) else frozenset((byte,))


def _one_byte_of(bytes_: Iterable[_Byte]) -> _Byte:
    """Return a byte that is any one of some bytes."""
    found = frozenset[int | _Written]().union(*map(_possible, bytes_))
    if found >= _ANY:
        return None
    return next(iter(found)) if len(found) == 1 else found


def _apart(byte: _Written, shown: Collection[int]) -> list[_Byte]:
    """Split an unknown byte into each of the values that reads show, and all others."""
    if byte.tied:
        return [byte]
    found: list[_Byte] = [*sorted(byte.options.intersection(shown))]
    rest = byte.options.difference(shown)
    if len(rest) == 1:
        found.append(min(rest))
    elif rest:
        found.append(replace(byte, options=rest))
    return found


def _seen(byte: _Byte) -> _Value:
    """Return the values that a read of a byte may return."""
    if byte is None or isinstance(byte, int):
        return byte
    parts = _possible(byte)
    return _either(p.options if isinstance(p, _Written) else p for p in parts)


def _reads(held: _Held, value: int) -> Iterator[tuple[_Held, bool]]:
    """Return what a byte holds after a read of a value, for each way to explain it.

    A store wrote one value.  So if its unknown byte is all that explains the read, the
    location has the value wherever it holds that byte.  With each way comes whether
    the byte was tied to another one.
    """
    parts = _possible(held[0])
    if value in parts:
        yield held, False
        return
    for part in parts:
        if isinstance(part, _Written) and value in part.options:
            now, later = (
                _one_byte_of(value if one == part else one for one in _possible(byte))
                for byte in held
            )
            yield (now, later), part.tied


def _is_tied(byte: _Byte) -> bool:
    """Whether a byte may be one that is tied to another one."""
    if isinstance(byte, frozenset):
        return any(map(_is_tied, byte))
    return isinstance(byte, _Written) and byte.tied


def _untied(byte: _Byte) -> list[_Byte]:
    """Return what a byte may be other than one that is tied to another one."""
    if not _is_tied(byte):
        return [byte]
    return [part for part in _possible(byte) if not _is_tied(part)]


def _tie(byte: _Byte, read: _Byte) -> _Byte:
    """Return a byte in which every unknown one that an AMO may have read is tied."""
    parts = _possible(read)
    return _one_byte_of(
        replace(part, tied=True)
        if isinstance(part, _Written) and part in parts
        else part
        for part in _possible(byte)
    )


def _stored_nothing(step: _Step) -> bool:
    """Whether the record shows no store: the instruction trapped, or its SC failed."""
    record = step.record
    return record.trap or bool(step.ins.kind == "sc" and record.rd and record.rd_value)


def _recorded(step: _Step) -> dict[int, int]:
    """Return the bytes that a record shows a scalar store, SC or AMO to have written.

    A record whose mask does not have all the bytes of the instruction shows none.
    """
    record, full = step.record, (1 << step.ins.size) - 1
    if record.write_mask != full:
        return {}
    return _bytes(record.address, full, record.write_data)


def _fits_base(ins: Decoded, address: int, base: tuple[int, int]) -> bool:
    """Whether an address has the place in its page that the base register gives.

    Address translation keeps that place.  The caller gives the known bits of the
    register and their value.
    """
    known, value = base
    return not (address - ins.imm ^ value) & known & (PAGE_BYTES - 1)


def _start_of_cut_load(
    ins: Decoded, record: Retired, base: tuple[int, int]
) -> int | None:
    """Return where in its page a load begins whose record has only one page's bytes.

    Such a load crosses into the next page.  Its record has the bytes up to the end of
    the first page or those from the start of the second one, and the load must begin
    at the place that the base register gives.  Any other record gives None.
    """
    mask, count = record.read_mask, record.read_mask.bit_count()
    if ins.kind != "load" or not 0 < count < ins.size:
        return None
    place = record.address % PAGE_BYTES
    if mask & (mask + 1) or place and place + count != PAGE_BYTES:
        return None
    place = place or PAGE_BYTES - (ins.size - count)
    return place if _fits_base(ins, place, base) else None


def _gives_address(ins: Decoded, record: Retired) -> bool:
    """Whether a record gives the address that a base register and an offset give.

    That of a store with other bytes than its instruction's is wrong, and the first
    element of a vector access may be elsewhere.
    """
    if record.trap or ins.kind not in _SCALAR:
        return False
    mask, full = record.write_mask, (1 << ins.size) - 1
    return mask == full or not mask and record.read_mask > 0


def _misfit(step: _Step, base: tuple[int, int]) -> tuple[str, str] | None:
    """Return a rule and a text if a record does not fit its scalar access.

    A store must show the instruction's bytes and the data of its register.  Every
    access must have the place in a page that its base register gives.  Only a load
    whose record lacks the bytes in one page has its address elsewhere.  What an AMO
    wrote is checked with what it read.
    """
    ins, record, mask = step.ins, step.record, step.record.write_mask
    if ins.kind not in _SCALAR or not (mask or record.read_mask):
        return None
    full = (1 << ins.size) - 1
    wanted = 0 if ins.kind in ("load", "lr") or _stored_nothing(step) else full
    if mask not in (0, wanted):
        return "store data", f"has write mask {mask:#x} instead of {wanted:#x}"
    if _start_of_cut_load(ins, record, base) is not None:
        return None
    if not _fits_base(ins, record.address, base):
        known, value = (bits % PAGE_BYTES for bits in base)
        if known == PAGE_BYTES - 1:
            place = (value + ins.imm) % PAGE_BYTES
            return "address", f"is not at {place:#x} in its page"
        place = record.address - ins.imm & known
        shown = f"{place:#x} instead of {value:#x} in bits {known:#x}"
        return "address", f"has a base register with {shown}"
    if mask and ins.kind != "amo":
        data, (known, value) = _join(_recorded(step).values()), step.held
        if (data ^ value) & known:
            where = "" if known == (1 << 8 * ins.size) - 1 else f" in bits {known:#x}"
            return "store data", f"wrote {data:#x} instead of {value:#x}{where}"
    return None


def _stores(step: _Step) -> tuple[_Value, ...]:
    """Return the bytes that a scalar store, SC or AMO writes, as its operands show."""
    if step.ins.kind != "amo":
        return step.operand
    results = _amo_results(step.ins.name, step.result, step.operand)
    return tuple(map(_either, zip(*results, strict=True)))


def _returned(step: _Step) -> int | None:
    """Return the bytes that a load read, where its record shows them."""
    ins, record = step.ins, step.record
    if ins.rd < FP and record.rd == ins.rd and ins.rd:
        return record.rd_value & ((1 << 8 * ins.size) - 1)
    return None


def _made(event: Event) -> dict[int, int]:
    """Return the bytes that an event stored, or the start of the line it changed."""
    return {event.addr: 0} if event.ev == "cmo" else event.bytes


def _place(event: Event) -> _Place:
    """Return the kind and the bytes of an L1D's store or cache-block operation."""
    return event.op or event.ev, tuple(_made(event))


def _same_tag(event: Event, tag: int | None) -> bool:
    """Whether an event can have the reorder-buffer tag of an instruction."""
    return None in (tag, event.tag) or event.tag == tag


def _based(step: _Step, address: int) -> _Fact:
    """Return what an instruction's base register held, from the access's address."""
    # A cache-block instruction gives any address in its block.
    bits = _BLOCK if step.ins.kind in ("zero", "cmo") else _ALL
    return step.record.hart, step.base, bits, (address - step.ins.imm) & bits


def _merge(held: tuple[int, int], fact: _Fact) -> tuple[int, int] | None:
    """Add a fact to a register's known bits, or return None if they do not agree."""
    (known, old), (_, _, bits, value) = held, fact
    if (old ^ value) & known & bits:
        return None
    return known | bits, old | value & bits


def _learn(known: _Known, facts: Collection[_Fact], shared: _Shared) -> _Known | None:
    """Return what facts change in what is known, or None if they do not all agree."""
    changed: dict[tuple[int, int], tuple[int, int]] = {}
    for fact in facts:
        key = fact[:2]
        merged = _merge(changed.get(key, known.get(key, (0, 0))), fact)
        if merged is None:
            return None
        changed[key] = merged
    for hart, group in {(fact[0], shared.get(fact[:2], ())) for fact in facts}:
        keys = {number: (hart, number) for number, _, _ in group}
        held = {n: changed.get(key, known[key]) for n, key in keys.items()}
        found = _share(group, held)
        if found is None:
            return None
        changed.update({keys[number]: base for number, base in found.items()})
    return changed


def _share(
    group: _Accesses, held: Mapping[int, tuple[int, int]]
) -> Mapping[int, tuple[int, int]] | None:
    """Return what the accesses through one register show of each other.

    ``held`` has what is known of the register for each access as a physical address.
    The register has one place in a page.  Accesses that are certain to have the same
    pages also have the same physical address.  The result is None if some do not agree.
    """
    place = 0, 0
    for known in held.values():
        found = _merge(place, (0, 0, *known))
        if found is None:
            return None
        place = found[0] % PAGE_BYTES, found[1] % PAGE_BYTES
    least, most = place[1], place[1] + (PAGE_BYTES - 1 & ~place[0])
    pages: dict[int, Hashable] = {}
    bases: dict[Hashable, tuple[int, int]] = {}
    for number, offset, size in group:
        first, last = _pages(least, offset, size), _pages(most, offset, size)
        pages[number] = first if first == last else number
        found = _merge(bases.get(pages[number], place), (0, 0, *held[number]))
        if found is None:
            return None
        bases[pages[number]] = found
    return {number: bases[page] for number, page in pages.items()}


def _shown(streams: Mapping[int, Sequence[Retired]]) -> Iterator[_Known]:
    """Return what the records show of the registers from before the streams began.

    A load whose record begins with a page and lacks some bytes may begin there itself
    or in the page before.  Where the other records leave that open, there is an answer
    for each.
    """
    known: dict[tuple[int, int], tuple[int, int]] = {}
    # By register, the facts of which each such load shows one.
    unsure: defaultdict[tuple[int, int], list[list[_Fact]]] = defaultdict(list)
    for hart, stream in streams.items():
        unwritten = set(range(1, 32))
        for record in stream:
            ins = decode(record.insn)
            facts: list[_Fact] = []
            if _gives_address(ins, record):
                if ins.base in unwritten:
                    # A physical address gives the register's place in a page, and
                    # address translation changes the rest.
                    place = record.address % PAGE_BYTES
                    cut = _start_of_cut_load(ins, record, (0, 0)) or place
                    facts = [
                        (hart, ins.base, PAGE_BYTES - 1, (start - ins.imm) % PAGE_BYTES)
                        for start in dict.fromkeys((cut, place))
                    ]
                if len(facts) > 1:
                    unsure[hart, ins.base].append(facts)
                    facts = []
                stored = ins.kind in ("store", "sc") and record.write_mask
                if stored and ins.value in unwritten:
                    bits = (1 << 8 * ins.size) - 1
                    facts.append((hart, ins.value, bits, record.write_data & bits))
            for fact in facts:
                held = known.get(fact[:2], (0, 0))
                known[fact[:2]] = _merge(held, fact) or held
            if not record.trap:
                unwritten.discard(record.rd)
    choices: list[list[tuple[_Fact, ...]]] = []
    for key, (first, *others) in unsure.items():
        fitting = [fact for fact in first if _merge(known.get(key, (0, 0)), fact)]
        shared = [fact for fact in fitting if all(fact in other for other in others)]
        # Records that do not agree have no answer, and the check reports one of them.
        choices.append([(fact,) for fact in shared or fitting] or [()])
    for chosen in itertools.product(*choices):
        yield {**known, **(_learn(known, [*itertools.chain(*chosen)], {}) or {})}


@dataclass
class _Addresses:
    """What the records show of the addresses of the accesses."""

    # What is known of the registers from before the streams began and of the numbers
    # that stand for a base register as a physical address.
    known: dict[tuple[int, int], tuple[int, int]]
    # The number of an access without a mask whose register gives no physical address,
    # by hart and RVFI order.  Accesses with the same number are as far apart as their
    # offsets.
    bases: dict[tuple[int, int], int] = field(default_factory=dict)
    # The accesses with numbers of their own whose register is the same but gives not
    # all of the place in a page.
    shared: dict[tuple[int, int], _Accesses] = field(default_factory=dict)
    # The harts with an address translation, and the stores, by hart and RVFI order,
    # whose record gives one address although their two pages are translated.
    translated: set[int] = field(default_factory=set)
    crossing: set[tuple[int, int]] = field(default_factory=set)


def _find_addresses(
    streams: Mapping[int, Sequence[Retired]], vector_bytes: int, first: _Known
) -> _Addresses:
    """Find what the records show of the addresses, given what registers first held.

    If the records of a hart show an address translation, a register gives only the
    place in a page.  The physical page of an access without a mask is that of the
    hart's other accesses to the same virtual page, if they have one.  Without a
    translation a register gives no physical address only if it is from before the
    stream, and another access through it may show it.
    """
    shown = _Addresses(dict(first))
    known = shown.known
    for hart, stream in streams.items():
        registers = [known.get((hart, number), (0, 0)) for number in range(32)]
        registers[0] = _ALL, 0
        written: dict[int, int] = {}  # the order of each register's last write
        # What accesses with a mask give as a register's first value and as the
        # physical page of a virtual one.
        bases: defaultdict[int, set[int]] = defaultdict(set)
        frames: defaultdict[Hashable, set[int]] = defaultdict(set)
        bare: list[tuple[int, Decoded, int | None, tuple[int, int]]] = []
        # Each store with a mask that crosses a page, by its RVFI order: its virtual
        # pages and the physical ones that its record gives.
        crossing: dict[int, dict[Hashable, int]] = {}
        translated = False
        for record in stream:
            ins, mask = decode(record.insn), record.write_mask or record.read_mask
            held, since = registers[ins.base], written.get(ins.base)
            if ins.kind in _ACCESSES and not record.trap and not mask:
                bare.append((record.order, ins, since, held))
            elif _gives_address(ins, record):
                start = record.address
                cut = _start_of_cut_load(ins, record, held)
                if cut is not None and start % PAGE_BYTES != cut:
                    start -= ins.size - mask.bit_count()  # it is in the page before
                base = start - ins.imm & _ALL
                pages = _pages(base, ins.imm, ins.size)
                if cut is not None:
                    # A record is cut only where the pages have addresses of their own.
                    translated = True
                    pages = pages[:1] if start == record.address else pages[1:]
                changed = (base ^ held[1]) & held[0]
                translated |= bool(changed)
                if since is None:
                    bases[ins.base].add(base)
                given = {
                    _virtual(ins.base, held, page): (base // PAGE_BYTES + page) % PAGES
                    for page in pages
                }
                for virtual, frame in given.items():
                    frames[virtual].add(frame)
                if ins.kind == "store" and len(pages) > 1:
                    crossing[record.order] = given
                    if changed >= PAGE_BYTES:
                        shown.crossing.add((hart, record.order))
            if record.rd and not record.trap:
                registers[record.rd] = _ALL, record.rd_value
                written[record.rd] = record.order
        for order, given in crossing.items():
            if any(frames[page] != {frame} for page, frame in given.items()):
                shown.crossing.add((hart, order))
        translated |= any(len(found) > 1 for found in bases.values())
        if translated:
            shown.translated.add(hart)
        numbers: dict[Hashable, int] = {}
        sharing: defaultdict[int, set[tuple[int, int, int]]] = defaultdict(set)
        for order, ins, since, held in bare:
            place, key = (held[0] % PAGE_BYTES, held[1] % PAGE_BYTES), (ins.base, since)
            size = vector_bytes if ins.kind in ("vload", "vstore") else ins.size
            whole = place[0] == PAGE_BYTES - 1
            if not translated:
                if since is not None or not bases[ins.base]:
                    continue
                where: Hashable = None
                place = _ALL, min(bases[ins.base])
            elif not whole:
                where = ins.imm, size
            else:
                pages = _pages(held[1], ins.imm, size)
                where = pages
                several = [frames[_virtual(ins.base, held, page)] for page in pages]
                starts = {
                    (frame - page) % PAGES
                    for page, found in zip(pages, several, strict=True)
                    for frame in found
                }
                if len(starts) == 1 and all(several):
                    place = _ALL, starts.pop() * PAGE_BYTES + place[1]
            number = numbers.setdefault((key, where), -1 - len(numbers))
            shown.bases[hart, order] = number
            known[hart, number] = place
            if translated and not whole:
                sharing[ins.base].add((number, ins.imm, size))
        for group in map(tuple, sharing.values()):
            shown.shared.update({(hart, number): group for number, _, _ in group})
    return shown


def _pages(base: int, offset: int, size: int) -> range:
    """Return the pages of an access, counted from that of its base register."""
    first = base % PAGE_BYTES + offset
    last = first + max(size, 1) - 1
    return range(first // PAGE_BYTES, last // PAGE_BYTES + 1)


def _virtual(register: int, held: tuple[int, int], page: int) -> Hashable:
    """Identify a page that is counted from that of a register's value."""
    known, value = held
    if known == _ALL:
        return (value // PAGE_BYTES + page) % PAGES
    return register, page


def _have_own(needs: Sequence[Collection[Hashable]]) -> bool:
    """Whether each of the needs can be met by something that meets no other one."""
    owner: dict[Hashable, int] = {}
    held: dict[int, Hashable] = {}
    for start in range(len(needs)):
        # Search breadth first through the needs whose own thing another could use.
        seekers: dict[Hashable, int] = {}
        queue = deque([start])
        free: Hashable = None
        while queue and free is None:
            seeker = queue.popleft()
            for thing in needs[seeker]:
                if thing in seekers:
                    continue
                seekers[thing] = seeker
                if thing not in owner:
                    free = thing
                    break
                queue.append(owner[thing])
        if free is None:
            return False
        while free is not None:
            seeker = seekers[free]
            owner[free] = seeker
            held[seeker], free = free, held.get(seeker)
    return True


class _Checker:
    """The state of one check.

    The registers from before the streams are taken as given, except where nothing is
    known of them.  Each violation comes with the facts that may mend it.
    """

    def __init__(
        self,
        streams: Mapping[int, Sequence[Retired]],
        events: Sequence[Event],
        options: Options,
        addresses: _Addresses,
        known: _Known,
        tried: Collection[_Fact],
        makes: dict[Hashable, bool],
        previous: _Checker | None = None,
    ) -> None:
        self.events = events
        self.options = options
        # What the records show, what the registers held when the streams began, facts
        # that need no further check, and what _makes_one found in this check and in
        # earlier ones.
        self.addresses = addresses
        self.known = known
        self.tried = tried
        self.makes = makes
        # The time of the log's last event.
        self.end = max((event.t for event in events), default=0)
        self.memory = _Memory()
        # The initial values of stored bytes that only a load or a fetch shows: those
        # that the previous check with the same registers found, and then the new ones.
        self.initial: dict[int, int] = dict(previous.initial) if previous else {}
        # For each byte, the reads that showed a value which the log does not have, each
        # with its check.
        self.showed: defaultdict[int, list[tuple[_Checker, int]]] = defaultdict(list)
        for address, value in self.initial.items():
            assert previous is not None
            self.memory.cells[address].values[0] = value
            self.showed[address] += previous.showed[address]
        self.graph = _Graph()
        self.report = Report()
        # For each of the first violations, the facts that may mend it, and whether no
        # facts can mend them all.
        self.ways: list[list[_Fact]] = []
        self.hopeless = False
        self.ops: dict[int, _Op] = {}
        # Stores and cache-block operations: all of them in log order, each hart's,
        # and each hart's stores by sector.
        self.visible: list[int] = []
        self.written: defaultdict[int, list[int]] = defaultdict(list)
        self.sectors: defaultdict[tuple[int, int], list[int]] = defaultdict(list)
        self.by_sector: defaultdict[int, list[int]] = defaultdict(list)
        # The accesses of which only a cache-block instruction shows the block.
        self.confined: list[_Step] = []
        self.steps = {hart: self._decode(hart, s) for hart, s in streams.items()}
        # The instructions whose store may have an event but has no known address.
        self.unplaced = {hart: self._group(steps) for hart, steps in self.steps.items()}
        # The stores of each instruction, by hart and position.
        self.stores_of: dict[tuple[int, int], list[int]] = {}
        # Each hart's L1D stores and cache-block operations by kind and bytes, and what
        # each byte got from its misaligned stores through the home.
        self.places: defaultdict[tuple[int, _Place], list[int]] = defaultdict(list)
        self.torn: dict[int, defaultdict[int, set[int]]]
        self.torn = {hart: defaultdict(set) for hart in streams}
        # What _makers, _misaligned and _fits found.
        self.makers: dict[tuple[int, _Place | None], dict[_Fact, _Group]] = {}
        self.fits: dict[_Fact, bool] = {}
        # Events that would be an instruction's but for their tag.
        self.mistagged: set[int] = set()
        # Each hart's stores by the bytes for which its stream does not give the data.
        self.unsure: dict[int, defaultdict[int, list[int]]]
        self.unsure = {hart: defaultdict(list) for hart in streams}
        # The bytes that a hart's vector stores of unknown extent may have written.
        self.loose: dict[int, set[int]] = {hart: set() for hart in streams}
        # The instructions' stores that are not in the log, and then the bytes that
        # each writes, which are none for a cache-block operation.
        self.deferred: list[_Part] = []
        self.pending_ops: dict[int, Mapping[int, _Value]] = {}
        # Each of those cache-block operations' home line, the entries that the bytes
        # of a cbo.inval got, and all such bytes.
        self.lines: dict[int, range] = {}
        self.exposes: dict[int, dict[int, int]] = {}
        self.exposed: set[int] = set()
        # For each load, those of its hart's missing operations whose entry it can have
        # read, by byte.  For each SC, its LR, and what that LR read of such entries.
        self.forwarded: defaultdict[int, dict[int, int]] = defaultdict(dict)
        self.paired: dict[int, int] = {}
        self.reserved: defaultdict[int, dict[int, int]] = defaultdict(dict)
        # For each load, the hart's other accesses that limit what it can have read.
        self.limits: defaultdict[int, set[int]] = defaultdict(set)
        # What loads show of the bytes that a missing AMO wrote.
        self.results: defaultdict[int, dict[int, int]] = defaultdict(dict)
        # Blocks that a cache-block operation names, the stage of each sector in each
        # logged cache-block operation's line, and the size of a home line.
        self.blocks: set[int] = set()
        self.maintained: dict[int, dict[int, int]] = {}
        sizes = {e.line_bytes for e in events if e.ev == "open" and e.line_bytes}
        if options.line_bytes:
            sizes = {options.line_bytes}
        if len(sizes) > 1:
            raise TraceError("event log: the homes have lines of different sizes")
        self.line_bytes = sizes.pop() if sizes else 0
        if self.steps and any(e.ev == "open" and e.store_wbuf for e in events):
            raise TraceError(
                "event log: the core has a store write buffer, whose stores cannot"
                " be matched to instructions"
            )

    def run(self) -> Report:
        """Check the execution, unless other register values may explain its stores."""
        self._replay()
        for hart in self.steps:
            self._claim_stores(hart)
        if any(self.ways):
            return self.report
        self._add_pending()
        self._learn_initial_values()
        for event in self.events:
            if event.ev in ("load", "read"):
                self.report.counts["samples"] += 1
                if not self._was_held(event):
                    self._bad_sample(event)
        self._order_stores()
        for hart in self.steps:
            self._follow(hart)
        self._order_devices()
        if self._check_global_order():
            self._order_pending()
        if self.report.accepted and self.confined:
            self._try_block(self.confined[0])
        return self.report

    def next_facts(self) -> tuple[list[list[_Fact]], bool]:
        """Return the sets of facts to try, and whether the violations rule out all.

        All the violations must go.  So the facts that alone may mend one of them are
        a single set, and else it is enough to try what may mend one of them.
        """
        fewest = min(self.ways, key=len)
        if self.hopeless or not fewest:
            return [[fact] for fact in next(filter(None, self.ways), [])], True
        if len(fewest) == 1:
            return [[ways[0] for ways in self.ways if len(ways) == 1]], False
        # What gives the most stores an event is likely to be right.
        found = {fact: sum(n for n, _ in self._matches(fact)) for fact in fewest}
        return [[fact] for fact in sorted(fewest, key=lambda f: -found[f])], False

    def _fail(
        self,
        axiom: str,
        rule: str,
        text: str,
        *cycle: tuple[int | str, str],
        ways: Iterable[_Fact] | None = None,
    ) -> None:
        named = tuple(
            (self.ops[op].name if isinstance(op, int) else op, relation)
            for op, relation in cycle
        )
        self.report.violations.append(Violation(axiom, rule, text, named))
        if len(self.ways) == _MENDED:
            return
        if ways is None:
            ways = self._other_sources(op for op, _ in cycle if isinstance(op, int))
        self.ways.append([fact for fact in dict.fromkeys(ways) if self._is_new(fact)])

    def _new_op(self, op: _Op) -> int:
        node = self.graph.node(is_op=True)
        self.ops[node] = op
        return node

    def _home_line_bytes(self) -> int:
        if not self.line_bytes:
            raise TraceError(
                "the size of a home line is unknown: no open event of the home has"
                " line_bytes, and none was given"
            )
        return self.line_bytes

    # -- The event log -------------------------------------------------------

    def _replay(self) -> None:
        """Follow the log: number the stores and give every byte its values."""
        harts = {NO_HART, *self.steps}
        for event in self.events:
            if self.steps and event.hart not in harts:
                raise TraceError(
                    f"event {event.n}: hart {event.hart} has no instruction stream"
                )
            sector = event.addr // SECTOR_BYTES
            if event.ev == "init":
                for address, value in event.bytes.items():
                    self.memory.cells[address].values[0] = value
            elif event.ev in ("load", "read"):
                if not 0 <= event.v0 <= event.v1 <= self.memory.version[sector]:
                    raise TraceError(
                        f"event {event.n}: no such versions: {event.v0} to {event.v1}"
                    )
            elif event.ev in ("store", "amo", "write", "cmo") or (
                event.ev == "sc" and event.ok
            ):
                who = f"hart {event.hart}" if event.hart != NO_HART else event.src
                what = event.op or event.ev
                text = f"{what} {event.addr:#x}"
                if event.ev != "cmo":
                    first, size = _runs(event.bytes)[0]
                    text = f"{what} {first:#x}={_join(event.bytes.values()):#x}"
                kind = event.op if event.op == "zero" else event.ev
                op = self._new_op(
                    _Op(event.hart, kind, f"{who}:n{event.n}", text, event)
                )
                self.visible.append(op)
                self.written[event.hart].append(op)
                if event.op == "zero":
                    self._home_line_bytes()  # cbo.zero needs it as the others do
                if event.ev == "cmo":
                    line_bytes = self._home_line_bytes()
                    if event.addr % line_bytes:
                        raise TraceError(
                            f"event {event.n}: {event.addr:#x} is not the start of"
                            " a line"
                        )
                    self.blocks.add(event.addr // BLOCK_BYTES)
                    self.maintained[op] = self.memory.maintain(event, op, line_bytes)
                else:
                    self.memory.write(event, op)
                    self.sectors[event.hart, sector].append(op)
                    self.by_sector[sector].append(op)

    def _pending(self, event: Event, version: int) -> Iterator[Mapping[int, _Value]]:
        """Return the bytes of the hart's stores that wait to be visible at a version.

        A hart's stores to one sector are issued in the order they become visible.
        """
        if event.ev != "load":
            return
        stores = self.sectors[event.hart, event.addr // SECTOR_BYTES]
        start = bisect_right(stores, version, key=lambda op: self._event(op).ver)
        for op in itertools.islice(stores, start, None):
            store = self._event(op)
            if store.t0 > event.t:
                return
            yield self.pending_ops.get(op, store.bytes)

    def _learn_initial_values(self) -> None:
        """Take unknown initial bytes from accesses that came before any store to them."""
        cells = self.memory.cells
        for event in self.events:
            if event.ev in ("load", "read"):
                waiting = self._pending(event, event.v0)
                pending = {address for made in waiting for address in made}
                known = {
                    a: b
                    for a, b in event.bytes.items()
                    if a not in pending and not cells[a].at(2 * event.v1 + 1)
                }
            elif event.ev == "amo":
                old = _bytes(event.addr, event.mask, event.old)
                known = {
                    a: b for a, b in old.items() if cells[a].at(2 * event.ver) == 1
                }
            else:
                continue
            missing = [a for a in known if cells[a].values[0] is None]
            if missing and event.ev == "load":
                sample = self._sample(event)
                for address in missing:
                    self.showed[address].append((self, sample))
            for address in missing:
                cells[address].values[0] = known[address]

    def _sample(self, event: Event) -> int:
        """Add an operation without a place for a sample.

        A load's may have some bytes of the hart's stores that are not in the log.
        """
        own = event.bytes if event.ev == "load" else {}
        return self._new_op(
            _Op(event.hart, event.ev, f"sample n{event.n}", "", event, None, own)
        )

    def _was_held(self, event: Event) -> bool:
        """Whether a sample equals the location at a version it may have seen.

        A hart's own sample may also contain its stores that are not yet visible.
        """
        wanted = event.bytes
        for stage in range(2 * event.v0, 2 * event.v1 + 2):
            held: dict[int, _Value] = {}
            for address in wanted:
                cell = self.memory.cells[address]
                held[address] = cell.value(cell.at(stage))
            if _agrees(held.values(), wanted.values()):
                return True
            for made in self._pending(event, stage // 2):
                held.update({a: b for a, b in made.items() if a in held})
                if _agrees(held.values(), wanted.values()):
                    return True
        return False

    def _bad_sample(self, event: Event) -> None:
        first, _ = _runs(event.bytes)[0]
        sector = event.addr // SECTOR_BYTES
        found = _join(event.bytes.values())
        who = f"hart {event.hart}" if event.hart != NO_HART else event.src
        text = f"event {event.n}: {who} sampled {first:#x}={found:#x}"
        ways = self._other_sources([self._sample(event)])
        for version in range(event.v0, -1, -1):
            old = Event(event.n, -1, "read", mask=event.mask, addr=event.addr)
            cells = [self.memory.cells[address] for address in old.bytes]
            values = [cell.values[cell.at(2 * version + 1)] for cell in cells]
            if None not in values and _agrees(values, event.bytes.values()):
                later = next(
                    op
                    for op in self.visible
                    if (store := self.ops[op].event) is not None
                    and store.ev != "cmo"
                    and store.addr // SECTOR_BYTES == sector
                    and store.ver > version
                    and set(store.bytes) & set(event.bytes)
                )
                self._fail(
                    "load value",
                    "stale sample",
                    f"{text}, the value before {self.ops[later].text}"
                    f" became visible as version {version + 1}",
                    (f"sample n{event.n}", "fr"),
                    (later, "visible before"),
                    ways=ways,
                )
                return
        self._fail(
            "load value",
            "unknown value",
            f"{text}, which no store left there",
            (f"sample n{event.n}", "rf"),
            ways=ways,
        )

    # -- The instruction streams ---------------------------------------------

    def _decode(self, hart: int, stream: Sequence[Retired]) -> list[_Step]:
        """Decode a stream and find the operands of its memory accesses."""
        # The known bits of each register and their value.
        registers = [self.known.get((hart, number), (0, 0)) for number in range(32)]
        registers[0] = _ALL, 0
        unwritten = set(range(1, 32))

        def held(register: int, bits: int = _ALL) -> int | None:
            """Return some bits of a register, or None if they are not all known."""
            if 0 <= register < FP:
                known, value = registers[register]
            else:
                known, value = self.known.get((hart, register), (0, 0))
            return None if bits & ~known else value & bits

        vector = _VectorLength(self.options.vector_register_bits)
        steps: list[_Step] = []
        for record in stream:
            ins = decode(record.insn)
            number = self.addresses.bases.get((hart, record.order), ins.base)
            step = _Step(record, ins, number, extent=ins.size)
            if not record.trap:
                mask = record.write_mask or record.read_mask
                if _start_of_cut_load(ins, record, registers[ins.base]) is not None:
                    pass  # nothing gives the address of the other bytes
                elif mask:
                    step.address = record.address
                elif (base := held(number, _based(step, 0)[2])) is not None:
                    step.address = (base + ins.imm) & _ALL
                    inferred = number < 0 or number in unwritten
                    self.report.counts["inferred addresses"] += inferred
                elif held(number, _BLOCK % PAGE_BYTES) is not None:
                    # Unless all of the place in a page is known, and not the page.
                    if held(number, PAGE_BYTES - 1) is None:
                        self.confined.append(step)
                if ins.kind in ("amo", "lr", "sc") and (step.address or 0) % ins.size:
                    self._fail(
                        "atomicity",
                        "alignment",
                        f"{step.name} {ins.name} {step.address:#x} did not trap",
                        (step.name, "misaligned"),
                    )
                    step.record = replace(record, trap=True)
                bits, value = registers[ins.value] if ins.value < FP else (0, 0)
                bits &= (1 << 8 * ins.size) - 1
                step.held = bits, value & bits
                if wrong := _misfit(step, registers[ins.base]):
                    rule, problem = wrong
                    text = f"{step.name} {ins.name} {record.address:#x} {problem}"
                    self._fail("load value", rule, text, (step.name, "shows"))
                place = None if mask else held(number, PAGE_BYTES - 1)
                if self._crosses(step, place):
                    self._fail(
                        "load value",
                        "address",
                        f"{step.name} {ins.name} crosses a page of translated addresses",
                        (step.name, "crosses"),
                    )
                if ins.kind == "vsetvl":
                    vector.configure(record.insn, held, record)
                elif ins.kind in ("vload", "vstore"):
                    step.extent = vector.extent(record.insn, ins.size)
                if record.rd:
                    registers[record.rd] = _ALL, record.rd_value
                    unwritten.discard(record.rd)
            steps.append(step)
        return steps

    def _crosses(self, step: _Step, base: int | None) -> bool:
        """Whether a scalar store writes to two pages that may lie anywhere.

        Such a store has two addresses, and nothing in a trace gives both.  If its
        record has all of its bytes, the records must show that the pages are
        translated.  Else the place in a page that its base register gives is enough,
        if that is known, once the records show a translation of its hart.
        """
        ins, hart = step.ins, step.record.hart
        if (hart, step.record.order) in self.addresses.crossing:
            return True
        if ins.kind != "store" or base is None or hart not in self.addresses.translated:
            return False
        return (base + ins.imm) % PAGE_BYTES + ins.size > PAGE_BYTES

    def _store_kind(self, ins: Decoded) -> str:
        """Return the home event kind that an instruction produces."""
        kind = ins.name.removeprefix("cbo.") if ins.kind == "cmo" else ins.kind
        return "flush" if self.options.inval_as_flush and kind == "inval" else kind

    def _group(self, steps: Sequence[_Step]) -> list[_Group]:
        """Return the instructions whose store has no known address, by address."""
        groups: dict[Hashable, _Group] = {}
        for position, step in enumerate(steps):
            ins = step.ins
            if ins.kind not in ("store", "amo", "sc", "zero", "cmo"):
                continue
            unsure = self._may_have_failed(step)
            if _stored_nothing(step) or step.address is not None and not unsure:
                continue
            kind = self._store_kind(ins)
            key: Hashable = (kind, step.base, ins.imm, ins.size)
            if step.address is not None:
                key = position
            groups.setdefault(key, _Group(kind, ins, position)).steps.append(step)
        return list(groups.values())

    def _is_cached(self, step: _Step) -> bool:
        low, high = self.options.cached
        return step.address is not None and low <= step.address < high

    def _may_have_failed(self, step: _Step) -> bool:
        """Whether neither the record nor a fact shows if an SC stored."""
        record, stored = step.record, (step.record.hart, _STORED + step.record.order)
        shown = record.rd or record.write_mask or stored in self.known
        return step.ins.kind == "sc" and not shown

    def _expected(self, step: _Step) -> list[tuple[str, Mapping[int, _Value]]]:
        """Return the kind and the bytes of each store of an instruction.

        A cache-block operation has a zero at the start of each home line instead.
        """
        ins, address = step.ins, step.address
        if address is None or not self._is_cached(step) or _stored_nothing(step):
            return []
        block = address // BLOCK_BYTES * BLOCK_BYTES
        match ins.kind:
            case "store" | "amo" | "sc" if not self._may_have_failed(step):
                written: Mapping[int, _Value] = _recorded(step)
                return [(ins.kind, written or dict(enumerate(_stores(step), address)))]
            case "vstore" if step.extent:
                return [("vstore", _split(address, step.extent, None))]
            case "cmo":
                name = self._store_kind(ins)
                lines = range(block, block + BLOCK_BYTES, self._home_line_bytes())
                return [(name, {line: 0}) for line in lines]
            case "zero":
                # Its two stores are sectors whatever the home's lines are, but it is
                # a cache-block operation, which needs their size.
                self._home_line_bytes()
                halves = (block, block + SECTOR_BYTES)
                return [("zero", _split(half, SECTOR_BYTES, 0)) for half in halves]
        return []

    def _claim_stores(self, hart: int) -> None:
        """Match each visible store of a hart to the instruction that made it.

        A hart's stores to the same bytes become visible in program order.  So each
        instruction in turn takes the oldest events that it can have made: those with
        its bytes and data that do not name another instruction and do not have
        another reorder-buffer tag.
        """
        named: defaultdict[int, list[int]] = defaultdict(list)
        waiting: defaultdict[_Place | tuple[str, int], deque[int]]
        waiting = defaultdict(deque)

        def queue(event: Event) -> deque[int] | list[int]:
            """Return where an event waits for its instruction."""
            if event.order is not None:
                return named[event.order]
            if event.ev == "write":
                return waiting[event.src, min(event.bytes) // SECTOR_BYTES]
            return waiting[_place(event)]

        for op in self.written[hart]:
            event = self._event(op)
            queue(event).append(op)
            if event.ev != "write":
                self.places[hart, _place(event)].append(op)
            elif event.src == "ma":
                for address, value in event.bytes.items():
                    self.torn[hart][address].add(value)
        vague = any(step.vague for step in self.steps[hart])
        loose, short = self._loose_bytes(hart, named) if vague else (set(), set())
        missing: list[_Part] = []
        for position, step in enumerate(self.steps[hart]):
            claimed: list[int] = []
            tag = step.record.tag
            for kind, wanted in self._expected(step):
                lacking, place = dict(wanted), (kind, tuple(wanted))
                # The writes through the home that may each be a part of the store.
                src = "vmu" if kind == "vstore" else ""
                if kind == "store" and min(wanted) % step.ins.size:
                    src = "ma"
                own = [
                    op
                    for op in named.get(step.record.order, ())
                    if place == _place(event := self._event(op))
                    or src
                    and src == event.src
                ]
                taken = self._take(own, tag, lacking)
                if kind == "vstore" and not loose.isdisjoint(lacking):
                    # Another vector store may have made its other writes.
                    lacking = {a: b for a, b in lacking.items() if a in short}
                else:
                    pools = [waiting[place]]
                    if src:
                        sectors = sorted({a // SECTOR_BYTES for a in wanted})
                        pools += [waiting[src, sector] for sector in sectors]
                    taken += self._take(heapq.merge(*pools), tag, lacking)
                for op in taken:
                    event = self._event(op)
                    queue(event).remove(op)
                    tag = event.tag if tag is None else tag
                    for address in event.bytes:
                        if not isinstance(wanted[address], int):
                            self.unsure[hart][address].append(op)
                claimed += taken
                if lacking:
                    missing.append(_Part(position, step, kind, wanted, lacking))
            if step.vague and not step.record.trap:
                # Every vector write that names it is one of its elements.
                names = named.get(step.record.order, [])
                claimed = [op for op in names if self._event(op).src == "vmu"]
                for op in claimed:
                    names.remove(op)
            for piece, op in enumerate(claimed):
                suffix = f".{piece}" if len(claimed) > 1 else ""
                self.ops[op].name = step.name + suffix
                self.ops[op].kind = step.ins.kind
                self.ops[op].position = position
            if claimed:
                self.stores_of[hart, position] = claimed
        left = [op for ops in (*named.values(), *waiting.values()) for op in ops]
        if vague:
            spare = {
                op for key, ops in waiting.items() if key[0] == "vmu" for op in ops
            }
            self.loose[hart].update(*(self._event(op).bytes for op in spare))
            self.report.counts["unattributed"] += len(spare)
            left = [op for op in left if op not in spare]
        self._unmatched_stores(hart, missing, sorted(left))

    def _event(self, op: int) -> Event:
        """Return the event of a store."""
        event = self.ops[op].event
        assert event is not None
        return event

    def _take(
        self, events: Iterable[int], tag: int | None, lacking: dict[int, _Value]
    ) -> list[int]:
        """Return the first events that fit, and remove their bytes from the rest."""
        taken = []
        for op in events:
            if not lacking:
                break
            event = self._event(op)
            made = _made(event)
            if not all(a in lacking and _may_be(lacking[a], made[a]) for a in made):
                continue
            if not _same_tag(event, tag):
                self.mistagged.add(op)
                continue
            for address in made:
                del lacking[address]
            taken.append(op)
        return taken

    def _loose_bytes(
        self, hart: int, named: Mapping[int, Sequence[int]]
    ) -> tuple[set[int], set[int]]:
        """Return the bytes of vector writes with no certain source.

        A vector store of unknown extent may have made any of the writes that name no
        instruction.  Where a byte has more of them than the other vector stores make,
        the source of those is not certain, nor that of the ones they overlap.  If the
        log may end early, those stores may be missing, so no source is certain.  The
        second set has the bytes that one of those stores has not written.
        """
        spare: Counter[int] = Counter()
        groups: list[set[int]] = []
        for op in self.written[hart]:
            if (event := self._event(op)).src == "vmu" and event.order is None:
                groups.append(set(event.bytes))
                spare.update(groups[-1])
        written = set(spare)
        for step in self.steps[hart]:
            for kind, wanted in self._expected(step):
                if kind == "vstore":
                    own = named.get(step.record.order, ())
                    left = set(wanted).difference(
                        *(self._event(op).bytes for op in own)
                    )
                    groups.append(left)
                    spare.subtract(left)
        if not self.options.complete:
            return written, set(spare) - written
        loose = {address for address, count in spare.items() if count > 0}
        while more := [group for group in groups if group & loose and group - loose]:
            loose.update(*more)
        return loose, {address for address, count in spare.items() if count < 0}

    def _unmatched_stores(
        self, hart: int, missing: list[_Part], left: list[int]
    ) -> None:
        """Report instructions without their store and stores without a cause.

        In a log that may end early, a store that left no event is not an error.
        It is kept to be ordered after every logged store.
        """
        self.hopeless |= not self._enough(hart, left)
        explained: set[int] = set()
        at: defaultdict[int, list[int]] = defaultdict(list)
        for op in left:
            if op not in self.mistagged and (event := self._event(op)).ev != "cmo":
                for address in event.bytes:
                    at[address].append(op)
        for part in missing:
            step, expected = part.step, part.wanted
            found = {op for address in expected for op in at.get(address, ())}
            overlapping = sorted(found - explained)
            whole = [
                op
                for op in overlapping
                if self._event(op).bytes.items() <= expected.items()
            ]
            text = f"{step.name} {step.ins.name}"
            ways: Iterable[_Fact] = ()
            if overlapping and not self.options.complete:
                ways = self._sources(hart, overlapping[0])
            elif part.kind == "store" and min(expected) % step.ins.size:
                # It may have taken a piece of another misaligned store instead of its
                # own.  Other stores have the same events whatever is unplaced.
                ways = self._misaligned(hart)
            if whole:
                explained |= set(overlapping)
                self._fail(
                    "atomicity",
                    "torn store",
                    f"{text} became visible in parts",
                    *((op, "visible before") for op in overlapping),
                    ways=ways,
                )
            elif overlapping:
                explained.add(overlapping[0])
                self._fail(
                    "load value",
                    "store data",
                    f"{text} became visible as {self.ops[overlapping[0]].text}",
                    (step.name, "wrote"),
                    (overlapping[0], "instead of"),
                    ways=ways,
                )
            elif self.options.complete:
                what = "cache-block operation" if step.ins.kind == "cmo" else "store"
                self._fail(
                    "progress",
                    f"lost {what}",
                    f"{text} never became visible",
                    (step.name, "not in the log"),
                    ways=ways,
                )
            else:
                self.deferred.append(part)
        for op in left:
            if op not in explained:
                why = " with its tag" if op in self.mistagged else ""
                self._fail(
                    "load value",
                    "phantom store",
                    f"{self.ops[op].name} {self.ops[op].text} has no instruction{why}",
                    (op, "no source"),
                    ways=self._sources(hart, op),
                )

    # -- Addresses that the streams do not give ------------------------------

    def _is_new(self, fact: _Fact) -> bool:
        """Whether a fact agrees with what is known and has not been tried."""
        known = self.known.get(fact[:2], (0, 0))
        merged = _merge(known, fact)
        if merged is None or merged == known:
            return False
        return not any(
            other[:2] == fact[:2] and _merge(merged, other) == merged
            for other in self.tried
        )

    def _try_block(self, step: _Step) -> None:
        """Look through a block for the base address of an access.

        The block is that of a cache-block instruction with the same base register.
        """
        hart, register = step.record.hart, step.base
        block = self.known[hart, register][1] & _BLOCK % PAGE_BYTES
        self._fail(
            "load value",
            "address",
            f"{step.name} {step.ins.name} fits no base address in the block at"
            f" {block:#x} in its page",
            (step.name, "address"),
            ways=[
                (hart, register, PAGE_BYTES - 1, block + low)
                for low in range(BLOCK_BYTES)
            ],
        )

    def _sources(self, hart: int, op: int) -> dict[_Fact, _Group]:
        """Return the unplaced instructions that can have made a store of a hart.

        Each group comes with the fact that says so.
        """
        event = self._event(op)
        if event.src:
            return self._misaligned(hart) if event.src == "ma" else {}
        return self._makers(hart, _place(event))

    def _makers(self, hart: int, place: _Place) -> dict[_Fact, _Group]:
        """Return the unplaced instructions that can have made the stores at a place.

        One that can have made any of these stores will do, because they become visible
        in program order: a later instruction then takes another one of them.  For the
        same reason the first instruction of a group has made one if any has, except
        that an SC may have failed.
        """
        if (hart, place) in self.makers:
            return self.makers[hart, place]
        found: dict[_Fact, _Group] = {}
        kind, addresses = place
        first = addresses[0]
        for group in self.unplaced[hart]:
            ins, steps = group.ins, group.steps
            size = {"zero": SECTOR_BYTES, "cmo": 1}.get(ins.kind, ins.size)
            if (
                group.kind != kind
                or addresses != tuple(range(first, first + size))
                or steps[0].address not in (None, first)
            ):
                continue
            fact = _based(steps[0], first)
            if steps[0].address is not None:
                fact = hart, _STORED + steps[0].record.order, 1, 1
            makers = steps if ins.kind == "sc" else steps[:1]
            if self._is_new(fact) and any(self._makes_one(s, place) for s in makers):
                found[fact] = group
        self.makers[hart, place] = self._fitting(found)
        return self.makers[hart, place]

    def _fitting(self, found: dict[_Fact, _Group]) -> dict[_Fact, _Group]:
        """Leave out facts with which a complete log lacks some store.

        If all of them do, then none can be right, but they still help the report.
        """
        if not self.options.complete:
            return found
        fitting = {fact: group for fact, group in found.items() if self._fits(fact)}
        self.hopeless |= bool(found) and not fitting
        return fitting or found

    def _makes_one(self, step: _Step, place: _Place) -> bool:
        """Whether an instruction can have made any of its hart's stores at a place."""
        hart, order = step.record.hart, step.record.order
        key = hart, order, step.held, place
        if key not in self.makes:
            ops = self.places[hart, place]
            self.makes[key] = any(self._can_make(step, op) for op in ops)
        return self.makes[key]

    def _fits(self, fact: _Fact) -> bool:
        """Whether all stores through a register can have their events, given a fact."""
        if fact not in self.fits:
            pairs = self._matches(fact)
            self.fits[fact] = all(found == stores for found, stores in pairs)
        return self.fits[fact]

    def _matches(self, fact: _Fact) -> Iterator[tuple[int, int]]:
        """Return how many stores of each group can have events, given a fact.

        The stores of one group are at one place.  So each of them in turn needs an
        event there after that of the one before it.  A pair has the number of those
        before the first that finds none, and the number of all.
        """
        hart, known = fact[0], _learn(self.known, [fact], self.addresses.shared)
        if known is None:
            yield 0, 1
            return
        for group in self.unplaced[hart]:
            ins = group.ins
            steps = [step for step in group.steps if not self._may_have_failed(step)]
            bits, value = known.get((hart, group.steps[0].base), (0, 0))
            if not steps or _based(steps[0], 0)[2] & ~bits:
                continue
            address = value + ins.imm & _ALL
            misaligned = ins.size and address % ins.size
            if misaligned and ins.kind != "store":
                yield 0, len(steps)
                continue
            for kind, wanted in self._expected(replace(steps[0], address=address)):
                ops = self.places.get((hart, (kind, tuple(wanted))), [])
                rest, found = iter(ops), 0
                for step in steps:
                    if misaligned:
                        fits = all(self._agree(hart, address, step))
                        fits = fits or any(self._can_make(step, op) for op in ops)
                    else:
                        fits = any(self._can_make(step, op) for op in rest)
                    if not fits:
                        break
                    found += 1
                yield found, len(steps)

    def _agree(self, hart: int, first: int, step: _Step) -> list[bool]:
        """Return whether each byte of a store can be in the home's misaligned writes."""
        written = self.torn[hart]
        return [
            any(_may_be(value, byte) for byte in written.get(address, ()))
            for address, value in enumerate(step.operand, first)
        ]

    def _can_make(self, step: _Step, op: int) -> bool:
        """Whether a store with the size and kind of an instruction's can be its own."""
        event, ins, record = self._event(op), step.ins, step.record
        if event.order not in (None, record.order) or not _same_tag(event, record.tag):
            return False
        data, (bits, value) = _join(event.bytes.values()), step.held
        if ins.kind == "zero":
            return not data
        if ins.kind != "amo":
            return ins.kind == "cmo" or not (data ^ value) & bits
        shift = 8 * (min(event.bytes) - event.addr)
        old = event.old >> shift & ((1 << 8 * ins.size) - 1)
        if record.rd and old != record.rd_value & ((1 << 8 * ins.size) - 1):
            return False
        read = old.to_bytes(ins.size, "little")
        return _amo_can_write(ins.name, read, step.operand, event.bytes.values())

    def _misaligned(self, hart: int) -> dict[_Fact, _Group]:
        """Return where unplaced stores can have made the home's misaligned writes.

        In a complete log each byte of such a store is in one of those writes, and in
        another one some byte of a group's first store is.
        """
        if (hart, None) in self.makers:
            return self.makers[hart, None]
        found: dict[_Fact, _Group] = {}
        for group in self.unplaced[hart]:
            size, step = group.ins.size, group.steps[0]
            if group.kind != "store" or size == 1:
                continue
            for first in sorted({a - i for a in self.torn[hart] for i in range(size)}):
                fact = _based(step, first)
                enough = all if self.options.complete else any
                if (
                    first % size
                    and enough(self._agree(hart, first, step))
                    and self._is_new(fact)
                ):
                    found[fact] = group
        self.makers[hart, None] = self._fitting(found)
        return self.makers[hart, None]

    def _enough(self, hart: int, left: Iterable[int]) -> bool:
        """Whether there can be instructions enough for the stores without one.

        Each group has its stores in one place.  So the places need groups of their
        own, with as many instructions as a place has stores.  The writes of misaligned
        stores do not count, because one store may make several.
        """
        events = (event for op in left if (event := self._event(op)).src != "ma")
        spare = Counter(map(_place, events))
        if len(spare) > _MENDED:
            return True  # too many to compare each with every group
        needs: defaultdict[Hashable, set[Hashable]] = defaultdict(set)
        for place, count in spare.items():
            found = self._makers(hart, place)
            if sum(len(group.steps) for group in found.values()) < count:
                return False
            for fact, group in found.items():
                # The lines of a block are one place.
                where = place if group.ins.size else (group.kind, fact[3])
                needs[where].add(id(group))
        return _have_own(list(needs.values()))

    def _other_sources(self, ops: Iterable[int]) -> Iterator[_Fact]:
        """Return facts that change what operations read, or which stores they are.

        What a load read also follows from the accesses that limit it, and from the
        reads that showed a value which the log does not have.  What an LR read decides
        which stores may not come before its SC.

        In a complete log every store of an unplaced instruction is one that no other
        instruction made, so nothing changes once those have a source.  In another
        log an instruction without an event may have stored anywhere.
        """
        if self.options.complete:
            return
        todo, seen = [(self, op) for op in ops], set()
        for check, op in todo:
            if (check, op) in seen:
                continue
            seen.add((check, op))
            entry, event = check.ops[op], check.ops[op].event
            todo += [(check, other) for other in check.limits.get(op, ())]
            if op in check.paired:
                todo.append((check, check.paired[op]))
            for address in entry.loaded or (event.bytes if event is not None else ()):
                todo += check.showed.get(address, ())
            if entry.position is None and not entry.loaded:
                continue
            for hart in self.steps if op in check.pending_ops else (entry.hart,):
                before = entry.position if hart == entry.hart else None
                yield from self._suppliers(hart, before, entry.loaded)
            stored = event is not None and event.ev not in ("load", "read")
            if stored and op not in check.pending_ops and entry.position is not None:
                for fact, group in check._sources(entry.hart, op).items():
                    if group.first < entry.position:
                        yield fact

    def _suppliers(
        self, hart: int, before: int | None, wanted: Mapping[int, int | None]
    ) -> Iterator[_Fact]:
        """Return where unplaced stores can supply one of the bytes that a read had.

        One that has the event of a store of unknown data can do so too, because that
        store may then have written another value.  A cbo.inval that is not in the log
        may bring back an earlier value of its block.
        """
        if self.options.complete or hart not in self.steps:
            return
        for op in itertools.chain(*(self.unsure[hart].get(a, ()) for a in wanted)):
            position = self.ops[op].position
            assert position is not None
            if before is None or position < before:
                for fact, group in self._sources(hart, op).items():
                    if group.first < position:
                        yield fact
        for group in self.unplaced[hart]:
            ins, step, values = group.ins, group.steps[0], group.values
            if before is not None and group.first >= before:
                continue
            if ins.kind == "cmo":
                if group.kind == "inval":
                    yield from (_based(step, address) for address in wanted)
                continue
            size = len(values)
            for address, byte in wanted.items():
                # Only a plain store may be misaligned.
                starts: Iterable[int] = (address // size * size,)
                if step.address is not None:
                    starts = (step.address,)
                elif ins.kind == "store":
                    starts = range(address - size + 1, address + 1)
                for first in starts:
                    if not first <= address < first + size:
                        continue
                    if byte is not None and not _may_be(values[address - first], byte):
                        continue
                    if step.address is not None:
                        yield hart, _STORED + step.record.order, 1, 1
                    else:
                        yield _based(step, first)

    def _add_pending(self) -> None:
        """Add the stores that are not in the log, as following every logged one.

        Nothing orders one of them against another hart's: the log gives no order
        among them.  No load can observe another hart's, but an AMO that is missing
        too may have come after it and read it.  The same holds for the cache-block
        operations.
        """
        n = self.events[-1].n if self.events else -1
        t = self.end + 1
        for part in self.deferred:
            step, record, ins = part.step, part.step.record, part.step.ins
            hart = record.hart
            # RVWMO makes a store atomic if it is scalar and aligned, and each half of
            # a cbo.zero is one store.  The bytes of another one are separate
            # operations.
            whole = ins.kind != "vstore" and (
                ins.kind != "store" or not min(part.wanted) % ins.size
            )
            sectors: defaultdict[int, dict[int, _Value]] = defaultdict(dict)
            for address, value in part.lacking.items():
                sectors[address // SECTOR_BYTES][address] = value
            self.report.counts["stores not in the log"] += len(sectors)
            pieces = [
                (sector, piece)
                for sector, lacking in sorted(sectors.items())
                for piece in (
                    [lacking] if whole else [{a: b} for a, b in lacking.items()]
                )
            ]
            claimed = self.stores_of.setdefault((hart, part.position), [])
            for sector, values in pieces:
                n += 1
                first = min(values)
                if ins.kind == "cmo":
                    event = Event(n, t, "cmo", hart, part.kind, addr=first)
                    text = f"{part.kind} {first:#x}"
                else:
                    if ins.kind == "vstore":
                        ev, what, src = "write", "", "vmu"
                    elif ins.kind in ("store", "zero"):
                        ev, what, src = "store", ins.kind, ""
                    else:
                        ev, what, src = ins.kind, "", ""
                    event = Event(n, t, ev, hart, what, src, first)
                    mask = sum(1 << (a - first) for a in values)
                    data = sum(
                        byte << 8 * (a - first)
                        for a, byte in values.items()
                        if isinstance(byte, int)
                    )
                    version = self.memory.version[sector] + 1
                    event = replace(event, mask=mask, data=data, ver=version)
                    text = f"{what or src or ev} {first:#x}"
                    if _are_known(values.values()):
                        text += f"={_join(event.bytes.values()):#x}"
                event = replace(event, t0=record.time or 0, order=record.order)
                name = f"{step.name}.pending"
                op = self._new_op(_Op(hart, ins.kind, name, text, event, part.position))
                if ins.kind == "amo":
                    old = record.rd_value if record.rd else None
                    self.ops[op].loaded = _split(first, ins.size, old)
                self.pending_ops[op] = {} if ins.kind == "cmo" else values
                self.visible.append(op)
                self.written[hart].append(op)
                claimed.append(op)
                if ins.kind == "cmo":
                    self.blocks.add(first // BLOCK_BYTES)
                    line = range(first, first + self._home_line_bytes())
                    self.lines[op] = line
                    entries = self.memory.defer_operation(hart, line, part.kind, op)
                    if entries:
                        self.exposes[op] = entries
                        self.exposed.update(entries)
                else:
                    self.memory.defer(hart, sector, values, op)
                    self.by_sector[sector].append(op)
                    # The L1D cannot forward a vector store, which it never holds.
                    if ins.kind != "vstore":
                        self.sectors[hart, sector].append(op)

    # -- Orders and values ---------------------------------------------------

    def _order_stores(self) -> None:
        """Add the coherence order.  Bytes with the same stores share its nodes.

        A cache-block operation acts as a store to its block, so it has a place among
        the stores to that block.
        """
        shared: dict[tuple[int | None, ...], list[int]] = {}
        for address, cell in self.memory.cells.items():
            key = tuple(cell.ops)
            if key not in shared:
                nodes, last, logged = [0], None, None
                for i in range(1, len(cell.ops)):
                    op = cell.ops[i]
                    if i == self.memory.logged(address):
                        logged = last
                    if self._first_of_hart(address, i):
                        last = logged
                    self.graph.edge(last, op)
                    last = self.graph.chain(last, op, "co")
                    nodes.append(last)
                shared[key] = nodes
            cell.after = shared[key]
        # Per block: the last cache-block operation and a node after the stores,
        # for the log and for each hart's stores that are not in it.
        in_log: tuple[dict[int, int], dict[int, int]] = ({}, {})
        unlogged: dict[int, tuple[dict[int, int], dict[int, int]]] = {}
        for op in self.visible:
            event = self.ops[op].event
            block = event.addr // BLOCK_BYTES if event is not None else 0
            if block not in self.blocks:
                continue
            maintained, stored = in_log
            if op in self.pending_ops:
                copied = (dict(in_log[0]), dict(in_log[1]))
                maintained, stored = unlogged.setdefault(self.ops[op].hart, copied)
            self.graph.edge(maintained.get(block), op, "co")
            if self.ops[op].kind == "cmo":
                self.graph.edge(stored.get(block), op, "co")
                maintained[block] = op
            else:
                stored[block] = self.graph.chain(stored.get(block), op)

    def _first_of_hart(self, address: int, index: int) -> bool:
        """Whether an entry is its hart's first store that is not in the log."""
        cell, logged = self.memory.cells[address], self.memory.logged(address)
        if index <= logged:
            return index == logged and index < len(cell.ops)
        earlier, later = cell.ops[index - 1], cell.ops[index]
        assert earlier is not None and later is not None
        return self.ops[later].hart != self.ops[earlier].hart

    def _successors(self, address: int, index: int) -> list[int]:
        """Return the entries of a byte that the coherence order puts next."""
        cell, logged = self.memory.cells[address], self.memory.logged(address)
        following = index + 1
        if following < logged:
            return [following]
        if index >= logged:  # the hart's own store, which is not in the log
            same = following < len(cell.ops) and not self._first_of_hart(
                address, following
            )
            return [following] if same else []
        return self._first_missing(address)

    def _first_missing(self, address: int) -> list[int]:
        """Return the entry of each hart's first store that is not in the log.

        An invalidate has an entry too, but it may leave what the log left.
        """
        cell, first = self.memory.cells[address], dict[int, int]()
        for index in range(self.memory.logged(address), len(cell.ops)):
            op = cell.ops[index]
            assert op is not None
            if op not in self.exposes:
                first.setdefault(self.ops[op].hart, index)
        return list(first.values())

    def _find(
        self,
        op: int,
        first: int,
        size: int,
        observed: int | None,
        sample: Event | None,
        own: _Index,
        floor: _Index,
        most: _Limits,
    ) -> _Range | None:
        """Return the oldest and the newest value that a read may have returned.

        This is the load value axiom.  At any point of the global memory order a load
        returns, for each byte, the newer of the last visible store and the hart's own
        last store.  ``most`` limits some bytes to the entries up to one.
        """
        memory, history = self.memory, self.memory.history(first, size)
        addresses = range(first, first + size)
        wanted = None if observed is None else observed.to_bytes(size, "little")

        def row(index: tuple[int, ...]) -> int:
            """Return the first entry in which every byte is at least this new."""
            pairs = zip(addresses, index, strict=True)
            stage = max(memory.cells[a].stages[i] for a, i in pairs)
            return bisect_right(history.starts, stage) - 1

        def fits(index: tuple[int, ...]) -> bool:
            return wanted is None or _agrees(memory.values(first, index), wanted)

        low, high = 0, len(history.starts) - 1
        if sample is not None:
            low = bisect_right(history.starts, 2 * sample.v0) - 1
            high = bisect_right(history.starts, 2 * sample.v1 + 1) - 1
        # Memory never held a value whose store is not in the log.
        beyond = [(a, memory.deferred[a]) for a in addresses if a in memory.deferred]
        beyond += [(a, most[a][0] + 1) for a in addresses if a in most]
        for address, entry in beyond:
            stages = memory.cells[address].stages
            if entry < len(stages):
                high = min(high, bisect_left(history.starts, stages[entry]) - 1)
        # Before this entry some own stores are not visible, and the load forwards.
        visible = row(own)
        found: list[tuple[int, ...]] = []
        rows = range(low, min(visible, high + 1))
        if all(own) and all(map(int.__lt__, history.index[visible - 1], own)):
            rows = rows[-1:]
        for entry in rows:
            index = tuple(map(max, own, history.index[entry]))
            if all(map(int.__ge__, index, floor)) and fits(index):
                found.append(index)
        start = max(low, visible, row(floor))
        if wanted is None:
            plain = [start, high] if start <= high else []
        else:
            same = history.by_value.get(_join(wanted), [])
            same = same[bisect_left(same, start) : bisect_right(same, high)]
            unknown = [
                entry
                for entry in history.unknown
                if start <= entry <= high and fits(history.index[entry])
            ]
            plain = sorted({*same[:1], *same[-1:], *unknown})
        found += [history.index[entry] for entry in plain]
        if not found:
            return None
        # Each byte of the first one is the oldest, and each of the last one the newest.
        # A byte with one source shows its value, whatever the others may have read.
        oldest, newest = found[0], found[-1]
        for address, low, high, value in zip(addresses, oldest, newest, wanted or ()):
            if low == high:
                self._learn_value(op, address, low, value)
        return oldest, newest

    def _learn_value(self, op: int, address: int, entry: int, value: int) -> None:
        """Take an unknown value of a byte from a read that can have no other source.

        This is the initial value, or what a store that is not in the log wrote.  After
        an invalidate it is that of the only entry that may have come back with it.
        """
        cell = self.memory.cells[address]
        if entry in cell.choices:
            kept = [i for i in cell.choices[entry] if _may_be(cell.values[i], value)]
            if len(kept) != 1:
                return
            entry = kept[0]
        if isinstance(cell.values[entry], int):
            return
        source = cell.ops[entry]
        if source is not None:
            if source not in self.pending_ops:
                return
            if self.ops[source].kind == "amo":
                self.results[source][address] = value
            else:
                made = self.pending_ops[source]
                self.pending_ops[source] = {**made, address: value}
        elif self.memory.logged(address) > 1:
            self.initial[address] = value
        cell.values[entry] = value
        self.showed[address].append((self, op))

    def _find_sampled(
        self,
        op: int,
        first: int,
        size: int,
        observed: int | None,
        sample: Event | None,
        order: _ProgramOrder | None,
        sc: int | None = None,
    ) -> _Found | None:
        """Narrow a read to the versions of its sample where that is possible.

        A value sampled too early is still allowed if a later version holds it too.  An
        implicit read has no program order and sees visible stores only.  If ``sc``
        succeeded after an LR, no store of another hart comes between what the LR read
        and the SC.  Where that leaves no version, the check of the pair reports it.
        """
        addresses = range(first, first + size)
        own = floor = (0,) * size
        if order is not None:
            own = tuple(order.own.get(a, 0) for a in addresses)
            floors = [order.floor.get(a, (0, 0)) for a in addresses]
            floor = tuple(limit for limit, _ in floors)
            if floor != own:
                self.limits[op].update(
                    by
                    for (limit, by), last in zip(floors, own, strict=True)
                    if limit > last
                )
        bounds: list[tuple[_Index, _Limits]] = [(floor, {})]
        if sc is not None:
            self.limits[op].add(sc)
            around = list(map(self._around, addresses, itertools.repeat(sc), floor))
            most = {a: (last, sc) for a, (_, last) in zip(addresses, around)}
            bounds = [(tuple(low for low, _ in around), most), (floor, most), *bounds]
        for lowest, limits in bounds:
            for versions in dict.fromkeys((sample, None)):
                search = op, first, size, observed, versions, own, lowest
                found = self._find(*search, limits)
                if found is not None:
                    return (*found, search)
        return None

    def _is_loose(self, source: int | None, reader: int) -> bool:
        """Whether a store of the reader's hart has no known instruction."""
        if source is None:
            return False
        store = self.ops[source]
        return store.hart == self.ops[reader].hart and store.position is None

    def _order_read(
        self, op: int, first: int, found: _Found, order: _ProgramOrder | None
    ) -> None:
        """Order a read after its source and before the stores that overwrote it.

        For a load the second part has to wait for what its hart did next.
        """
        edges: dict[tuple[int | None, int | None, str], None] = {}
        oldest, newest, search = found
        self.report.counts["ambiguous reads"] += oldest != newest
        for address, low, high in zip(itertools.count(first), oldest, newest):
            cell = self.memory.cells[address]
            source, several = cell.ops[low], low != high
            if source in self.pending_ops:
                self.forwarded[op][address] = source
            if order is None:
                edges[source, op, "rf"] = None
                continue
            # An own store whose place is not known may be the source instead of these,
            # or come between two loads.
            vague = address in self.loose[self.ops[op].hart]
            value = self.ops[op].loaded.get(address)
            if value is not None and not vague:
                # Loads that returned different values read different stores, and so
                # they keep their program order.
                last, those, before = order.returned.get(address, (value, None, None))
                if last != value:
                    before = before if those is None else those
                    last, those = value, None
                edges[before, op, "po"] = None
                if several or low in cell.choices or source in self.pending_ops:
                    those = self.graph.chain(those, op)
                if those is not None or before is not None:
                    order.returned[address] = last, those, before
            if low > order.own.get(address, 0):
                # A store of the reader's own hart whose place is not known may have
                # reached it before it became visible.
                if not self._is_loose(source, op):
                    edges[source, op, "rf"] = None
            elif source is not None and not (several and vague):
                # If the load read a later store of another hart instead, that one came
                # after this store, and so did the load.
                if self.ops[source].kind in ("amo", "sc"):
                    edges[source, op, "rfi"] = None
                edges[order.forwards.get(source), op, "rfi"] = None
            if low > order.floor.get(address, (0, 0))[0]:
                order.floor[address] = low, op
        for edge in edges:
            self.graph.edge(*edge)
        if order is None:
            self._order_overwritten(op, first, newest)
        else:
            order.accesses.append(
                (op, first, newest, search if oldest != newest else None)
            )

    def _order_overwritten(self, op: int, first: int, newest: Iterable[int]) -> None:
        """Order a read before what overwrote the newest that it may have returned."""
        edges: dict[int, None] = {}
        for address, index in enumerate(newest, first):
            cell = self.memory.cells[address]
            for later in self._successors(address, index):
                store = cell.ops[later]
                assert store is not None
                edges[store] = edges[cell.after[later]] = None
        for node in edges:
            self.graph.edge(op, node, "fr")

    def _look_back(self, order: _ProgramOrder) -> None:
        """Order a hart's loads before the stores that overwrote what they read.

        A load can have read nothing newer than what the hart's next load of the byte
        did, and nothing as new as its next store.
        """
        reserved: dict[int, _Index] = {}
        # What is left for a load by the accesses after it.
        most: dict[int, tuple[int, int]] = {}
        for op, first, newest, search in reversed(order.accesses):
            if not newest:
                if op in self.maintained:
                    for base, stage in self.maintained[op].items():
                        for address in range(base, base + SECTOR_BYTES):
                            if address not in self.memory.cells:
                                continue
                            cell = self.memory.cells[address]
                            idx = bisect_left(cell.stages, stage)
                            # Only this invalidate's own entry is strictly after an
                            # earlier load; a peer's at the same stage may have run
                            # before the load.
                            if idx < len(cell.ops) and cell.ops[idx] == op:
                                cap = idx - 1
                            else:
                                cap = bisect_right(cell.stages, stage) - 1
                            most[address] = min((cap, op), most.get(address, (cap, op)))
                    continue
                event = self._event(op)
                for address in event.bytes:
                    stages = self.memory.cells[address].stages
                    most[address] = bisect_left(stages, 2 * event.ver) - 1, op
                continue
            lower = {
                most[address][1]
                for address, index in enumerate(newest, first)
                if address in most and most[address][0] < index
            }
            if search and lower:
                # The load came earlier than the first search told, and so its versions
                # are no newer than those.  What an SC left to its LR holds for them too.
                self.limits[op] |= lower
                found = self._find(*search, most)
                newest = newest if found is None else found[1]
            for address, index in enumerate(newest, first):
                most[address] = min((index, op), most.get(address, (index, op)))
            self._order_overwritten(op, first, newest)
            if self.ops[op].kind == "lr":
                reserved[op] = newest
        for step, sc, pair in order.pairs:
            self._check_pair(step, sc, pair, reserved.get(pair.op, ()))

    def _bad_load(
        self, order: _ProgramOrder, op: int, first: int, size: int, observed: int
    ) -> None:
        """Explain a load whose value the hart could not observe any more."""
        memory, history = self.memory, self.memory.history(first, size)
        text = f"{self.ops[op].name} {self.ops[op].text}"
        wanted = observed.to_bytes(size, "little")
        for index in reversed(history.index):
            if not _agrees(memory.values(first, index), wanted):
                continue
            for address, entry in zip(itertools.count(first), index):
                limit, witness = order.floor.get(address, (0, 0))
                newer = memory.cells[address].ops[limit]
                if entry >= limit or newer is None:
                    continue
                what = f"{self.ops[newer].name} {self.ops[newer].text}"
                if witness == newer:
                    self._fail(
                        "coherence",
                        "CoWR",
                        f"{text} is older than the hart's own {what}",
                        (op, "fr"),
                        (newer, "po"),
                    )
                elif self.ops[witness].kind == "cmo":
                    self._fail(
                        "coherence",
                        "CoWR",
                        f"{text} is older than {what}, which came before"
                        f" {self.ops[witness].name}",
                        (op, "fr"),
                        (newer, "co"),
                        (witness, "po"),
                    )
                else:
                    self._fail(
                        "coherence",
                        "CoRR",
                        f"{text} is older than {what}, which"
                        f" {self.ops[witness].name} had already read",
                        (op, "fr"),
                        (newer, "rf"),
                        (witness, "po"),
                    )
                return
        # A store that is not in the log never reached memory.
        values = [
            memory.cells[a].values[: memory.deferred.get(a)]
            for a in range(first, first + size)
        ]
        torn = all(byte in held for byte, held in zip(wanted, values, strict=True))
        self._fail(
            "load value",
            "torn load" if torn else "unknown value",
            f"{text}, which the location never held" + (" at one time" if torn else ""),
            (op, "rf"),
        )

    def _blocks(self, addresses: Iterable[int]) -> set[int]:
        return {a // BLOCK_BYTES for a in addresses} & self.blocks

    def _store(self, order: _ProgramOrder, step: _Step, op: int) -> None:
        """Order a visible store and check it against the hart's earlier accesses."""
        event, ins = self.ops[op].event, step.ins
        assert event is not None
        if ins.kind == "cmo":
            order.add(op, "C", ins, {event.addr // BLOCK_BYTES})
            for address, index in self.exposes.get(op, {}).items():
                order.own[address] = index
                order.floor[address] = index, op
            for base, stage in self.maintained.get(op, {}).items():
                for address in range(base, base + SECTOR_BYTES):
                    if address not in self.memory.cells:
                        continue
                    cell = self.memory.cells[address]
                    index = cell.at(stage)
                    limit, _ = order.floor.get(address, (0, 0))
                    if index > limit:
                        order.floor[address] = index, op
                    order.returned.pop(address, None)
            if op in self.maintained:
                order.accesses.append((op, 0, (), None))
            return
        order.add(
            op, "RW" if ins.kind == "amo" else "W", ins, self._blocks(event.bytes)
        )
        order.stored(op, ins)
        failed = False
        for address in event.bytes:
            cell = self.memory.cells[address]
            index = bisect_left(cell.stages, 2 * event.ver)
            limit, witness = order.floor.get(address, (0, 0))
            if index <= limit and not failed:
                failed = True
                newer = cell.ops[limit]
                assert newer is not None
                what = f"{self.ops[op].name} {self.ops[op].text}"
                text = f"{what} became visible"
                if witness == newer:
                    self._fail(
                        "coherence",
                        "CoWW",
                        f"{text} before the hart's earlier"
                        f" {self.ops[newer].name} {self.ops[newer].text}",
                        (newer, "po"),
                        (op, "co"),
                    )
                elif self.ops[witness].kind == "cmo":
                    if newer == op:
                        self._fail(
                            "coherence",
                            "CoWW",
                            f"{text} before the hart's earlier"
                            f" {self.ops[witness].name} {self.ops[witness].text}",
                            (witness, "po"),
                            (op, "co"),
                        )
                    else:
                        self._fail(
                            "coherence",
                            "CoWW",
                            f"{text} before {self.ops[newer].text}, which came before"
                            f" {self.ops[witness].name}",
                            (witness, "po"),
                            (op, "co"),
                            (newer, "co"),
                        )
                elif newer == op:
                    self._fail(
                        "coherence",
                        "CoRW",
                        f"{self.ops[witness].name} read the later {what}",
                        (witness, "po"),
                        (op, "rf"),
                    )
                else:
                    self._fail(
                        "coherence",
                        "CoRW",
                        f"{text} before {self.ops[newer].text}, which"
                        f" {self.ops[witness].name} had already read",
                        (witness, "po"),
                        (op, "co"),
                        (newer, "rf"),
                    )
            order.own[address] = index
            order.floor[address] = max(limit, index), op if index > limit else witness
            order.returned.pop(address, None)
        order.accesses.append((op, 0, (), None))

    def _amo(self, step: _Step, op: int) -> None:
        """Check that an AMO read the value that it replaced, and what it wrote."""
        event, ins, record = self._event(op), step.ins, step.record
        size, first = ins.size, min(event.bytes)
        full = (1 << 8 * size) - 1
        # RV64 sign-extends the result of a word AMO.
        if record.rd and size == 4:
            extended = _signed(record.rd_value & full, 32) & (1 << 64) - 1
            if extended != record.rd_value:
                self._fail(
                    "load value",
                    "extension",
                    f"{step.name} {ins.name} returned {record.rd_value:#x}",
                    (step.name, "rf"),
                )
        if op in self.pending_ops:
            # Where it comes among the other missing stores is not known yet.
            if record.rd and _are_known(self.pending_ops[op].values()):
                self._amo_result(step, op, first, record.rd_value & full)
            return
        cells = [self.memory.cells[first + i] for i in range(size)]
        replaced = tuple(bisect_left(cell.stages, 2 * event.ver) - 1 for cell in cells)
        held = self.memory.values(first, replaced)
        # The log has what the AMO read.
        reads = [event.old >> 8 * (first - event.addr) & full]
        reads += [record.rd_value & full] if record.rd else []
        for value in reads:
            if not _agrees(held, value.to_bytes(size, "little")):
                if not self._amo_read_older(step, op, first, replaced, value):
                    self._amo_read_unknown(step, op, first, value)
                return
        if reads[0] != reads[-1]:
            # After an invalidate the location may have held either.
            self._fail(
                "load value",
                "sample",
                f"{step.name} {ins.name} {first:#x} returned {reads[-1]:#x}, but its"
                f" event read {reads[0]:#x}",
                (op, "rf"),
            )
            return
        for i, value in enumerate(reads[-1].to_bytes(size, "little")):
            self._learn_value(op, first + i, replaced[i], value)
        self._amo_result(step, op, first, reads[-1])

    def _amo_read_older(
        self,
        step: _Step,
        op: int,
        first: int,
        replaced: tuple[int, ...],
        value: int,
        ways: Iterable[_Fact] | None = None,
    ) -> bool:
        """Report an AMO that read an older value than its write replaced, if it did."""
        size = step.ins.size
        cells = [self.memory.cells[first + i] for i in range(size)]
        text = f"{step.name} {step.ins.name} {first:#x}"
        wanted = value.to_bytes(size, "little")
        for index in reversed(self.memory.history(first, size).index):
            if any(map(int.__gt__, index, replaced)) or not _agrees(
                self.memory.values(first, index), wanted
            ):
                continue
            between = next(
                (
                    cell.ops[old + 1]
                    for cell, old, new in zip(cells, index, replaced, strict=True)
                    if old < new
                ),
                None,
            )
            if between is None:
                continue
            self._fail(
                "atomicity",
                "AMO",
                f"{text} read {value:#x}, but {self.ops[between].name}"
                f" {self.ops[between].text} came before its write",
                (op, "fr"),
                (between, "co"),
                ways=ways,
            )
            return True
        return False

    def _amo_read_unknown(
        self,
        step: _Step,
        op: int,
        first: int,
        value: int,
        ways: Iterable[_Fact] | None = None,
    ) -> None:
        """Report an AMO that read a value which no store left."""
        self._fail(
            "load value",
            "unknown value",
            f"{step.name} {step.ins.name} {first:#x} read {value:#x}, which the location"
            " never held",
            (op, "rf"),
            ways=ways,
        )

    def _amo_result(self, step: _Step, op: int, first: int, value: int) -> None:
        """Check what an AMO wrote, given what it read and its operand if known."""
        ins, written = step.ins, self._event(op).bytes.values()
        read = value.to_bytes(ins.size, "little")
        if _amo_can_write(ins.name, read, step.operand, written):
            return
        text = f"{step.name} {ins.name} {first:#x} wrote {_join(written):#x}"
        if _are_known(step.operand):
            expected = _amo_result(ins.name, value, _join(step.operand), ins.size)
            text += f" instead of {expected:#x}"
        else:
            text += f", which no operand makes of {value:#x}"
        self._fail("atomicity", "AMO result", text, (op, "wrote"))

    def _order_pending(self) -> None:
        """Look for an order of the missing stores that explains what was read.

        An AMO that is not in the log read what the log left, with those of the other
        missing stores applied over it that came first.  A load after a missing store
        of its hart read that store, because no load can have read another hart's.  So
        none of those to the same byte comes between the two, and neither does one
        between a missing store that an LR read and the SC.  A missing cbo.inval may
        bring back any value since the last clean or flush, for a missing AMO and for a
        later load of its hart.  The graph gives the orders that hold among all of
        these, such as that of a fence, and nothing else does.
        """
        if any(step.vague for steps in self.steps.values() for step in steps):
            return  # a vector store may have supplied any value
        harts: defaultdict[int, set[int]] = defaultdict(set)
        for op in self.pending_ops:
            for address in self._reach(op):
                harts[address].add(self.ops[op].hart)
        # The bytes for which an operation's place among the others matters.  Where only
        # one hart's operations are missing, a load counts just for what it shows.
        bytes_of: dict[int, set[int]] = {}
        for op, sources in self.forwarded.items():
            loaded = self.ops[op].loaded
            bytes_of[op] = {
                a
                for a, source in sources.items()
                if len(harts[a]) > 1
                or loaded.get(a) is not None
                and self._depends_on_order(source, a)
            }
        for op, sources in self.reserved.items():
            bytes_of[op] = {a for a in sources if len(harts[a]) > 1}
        for op, made in self.pending_ops.items():
            if self.ops[op].kind == "amo":
                bytes_of[op] = set(made)
        explained = {op: found for op, found in bytes_of.items() if found}
        read: set[int] = set().union(*explained.values())
        for op in self.pending_ops:
            bytes_of[op] = bytes_of.get(op, set()) | read & self._reach(op)
        left = sorted(op for op, found in bytes_of.items() if found)
        after = {op: self.graph.reached(op) for op in left}
        undecided = False
        while left:
            # Operations without a common byte or an order between them do not affect
            # each other.
            group, others = [left[0]], left[1:]
            for op in group:
                near = [
                    other
                    for other in others
                    if other in after[op]
                    or op in after[other]
                    or bytes_of[op] & bytes_of[other]
                ]
                group += near
                others = [other for other in others if other not in near]
            left = others
            wanted = {op: explained[op] for op in sorted(group) if op in explained}
            possible = self._can_order(group, wanted, after)
            undecided |= possible is None
            if possible is False:
                for op in list(wanted):
                    fewer = {other: wanted[other] for other in wanted if other != op}
                    if self._can_order(group, fewer, after) is False:
                        wanted = fewer
                self._bad_order(list(wanted), group)
        # Another error is one whatever the answer would have been.
        if undecided and self.report.accepted:
            raise TraceError(
                "event log: too many stores are missing to decide their order, or"
                " they may have written too many values"
            )

    def _reach(self, op: int) -> set[int]:
        """Return the bytes for which an operation that is not in the log matters.

        A cache-block operation matters where an invalidate is missing too.
        """
        made = self.pending_ops.get(op, {})
        return self.exposed.intersection(self.lines.get(op, ())).union(made)

    def _depends_on_order(self, source: int, address: int) -> bool:
        """Whether what a missing operation leaves may depend on earlier ones.

        It does not where the stream or a load of the hart shows the value.
        """
        return not isinstance(self.pending_ops[source].get(address), int)

    def _can_order(
        self,
        group: Collection[int],
        wanted: Mapping[int, set[int]],
        after: Mapping[int, set[int]],
        shown: _Reads | None = None,
    ) -> bool | None:
        """Whether some order of missing stores explains some operations.

        Each of these comes with the bytes that matter for it.  An unknown byte stands
        for all its values until a read shows it.  If that is not enough to decide, a
        second search tries each value that some read shows, which ``shown`` has.  The
        result is None if there are too many orders, or if each order that seems to
        explain the operations has a read of a byte that is tied to another one.
        """
        addresses = sorted(set().union(*wanted.values()))
        ops = [
            op
            for op in sorted(group, key=lambda op: (op in self.pending_ops, op))
            if op in wanted or not self._reach(op).isdisjoint(addresses)
        ]
        values_of = shown or {}
        starts = [self._held_after_log(a, values_of.get(a, ())) for a in addresses]
        if math.prod(map(len, starts)) > _STATES:
            return None
        place = {op: 1 << i for i, op in enumerate(ops)}
        earlier = {
            op: sum(place[other] for other in ops if op in after[other]) for op in ops
        }
        goal = sum(place[op] for op in wanted)
        # Each state is the operations that came first, what they leave, and whether
        # one of them read a byte that is tied to another one.
        todo = [(0, start, False) for start in itertools.product(*starts)]
        found = set(todo)
        undecided = False
        while todo:
            done, values, unsure = todo.pop()
            if done & goal == goal:
                if not unsure:
                    return True
                undecided = True
                continue
            held = dict(zip(addresses, values, strict=True))
            waiting = {op for op in ops if not done & place[op]}
            for op in ops:
                if op not in waiting or earlier[op] & ~done:
                    continue
                if self._comes_between(op, wanted, waiting):
                    continue
                ways: list[tuple[Mapping[int, _Held], bool]] = [(held, False)]
                if op in wanted:
                    ways = self._ways(op, held, waiting)
                for before, tied in ways:
                    for changed in self._changed(op, before, values_of):
                        left = tuple(changed.get(a, before[a]) for a in addresses)
                        state = done | place[op], left, unsure or tied
                        if state not in found:
                            if len(found) >= _STATES:
                                return None
                            found.add(state)
                            todo.append(state)
                # A load that shows no unknown byte changes nothing for the others.  So
                # it may as well come next, and no other choice matters.
                if op not in self.pending_ops and ways and ways[0][0] is held:
                    break
        if undecided and shown is None:
            read: defaultdict[int, set[int]] = defaultdict(set)
            for op in wanted:
                for address, byte in self.ops[op].loaded.items():
                    if byte is not None:
                        read[address].add(byte)
            return self._can_order(group, wanted, after, read)
        return None if undecided else False

    def _held_after_log(self, address: int, shown: Collection[int]) -> list[_Held]:
        """Return what the log left in a byte, for each way to split its initial value."""
        cell, last = self.memory.cells[address], self.memory.logged(address) - 1
        kept = cell.choices.get(last, frozenset((last,)))
        dirty = self.memory.dirty(address) if address in self.exposed else None

        def one_of(entries: Iterable[int], initial: _Byte) -> _Byte:
            return _one_byte_of(cell.values[i] if i else initial for i in entries)

        initial = _Written(None, _options(cell.values[0]))
        found = (
            (one_of(kept, first), None if dirty is None else one_of(dirty, first))
            for first in _apart(initial, shown)
        )
        return list(dict.fromkeys(found))

    def _changed(
        self, op: int, held: Mapping[int, _Held], shown: _Reads
    ) -> Iterator[Mapping[int, _Held]]:
        """Return the bytes that an operation leaves changed, in each possible way."""
        if op not in self.pending_ops:
            yield {}
        elif op in self.lines:
            bytes_held = {a: held[a] for a in self.lines[op] if a in held}
            if op in self.exposes:
                yield {a: (dirty, dirty) for a, (_, dirty) in bytes_held.items()}
            else:
                yield {a: (value, value) for a, (value, _) in bytes_held.items()}
        else:
            hidden = self._hides_what_it_read(op)
            for made in self._made(op, held, shown):
                yield {
                    a: (
                        byte,
                        _one_byte_of((byte, _tie(dirty, now) if hidden else dirty)),
                    )
                    for a, byte in made.items()
                    for now, dirty in (held.get(a, (None, None)),)
                    if a in held
                }

    def _made(
        self, op: int, held: Mapping[int, _Held], shown: _Reads
    ) -> Iterator[Mapping[int, _Byte]]:
        """Return the bytes that a missing store may write, given what memory holds.

        Only an AMO whose record does not show them depends on that.  A store wrote one
        value, which all that read it have in common.  So an unknown byte stands for
        what it wrote until a read shows that.
        """
        made, entry = self.pending_ops[op], self.ops[op]
        read = self.results.get(op, {})
        ways: list[tuple[Sequence[tuple[_Value, ...]], Sequence[bool]]]
        ways = [((tuple(made.values()),), [False] * len(made))]
        if entry.kind == "amo" and not _are_known(made.values()):
            assert entry.position is not None
            step = self.steps[entry.hart][entry.position]
            ways = [
                (_amo_results(step.ins.name, read, step.operand), ties)
                for read, ties in self._inputs(op, held)
            ]
        for results, ties in ways:
            for result in results:
                options = [
                    _options(some) & (_options(read[a]) if a in read else _ANY)
                    for a, some in zip(made, result, strict=True)
                ]
                if not all(options):
                    continue
                bytes_ = (
                    _apart(_Written(op, some, tied), shown.get(a, ()))
                    for a, some, tied in zip(made, options, ties, strict=True)
                )
                for value in itertools.product(*bytes_):
                    yield dict(zip(made, value, strict=True))

    def _inputs(
        self, op: int, held: Mapping[int, _Held]
    ) -> Iterator[tuple[tuple[_Value, ...], Sequence[bool]]]:
        """Return what a missing AMO may have read, given what memory holds.

        With each way comes, for each byte of the result, whether that is then tied to
        what the AMO read.  The first way has none of these if there is one.
        """
        entry = self.ops[op]
        assert entry.position is not None
        step = self.steps[entry.hart][entry.position]
        if not self._hides_what_it_read(op):
            yield step.result, [False] * len(step.result)
            return
        found = [held[a][0] if a in held else None for a in self.pending_ops[op]]
        free = [_untied(byte) for byte in found]
        if all(free):
            yield (
                tuple(_seen(_one_byte_of(parts)) for parts in free),
                [False] * len(free),
            )
        if any(map(_is_tied, found)):
            read = tuple(map(_seen, found))
            results = _amo_results(step.ins.name, read, step.operand)
            # A byte that is the same whichever of these it read tells nothing of that.
            every = map(_either, zip(*results, strict=True))
            yield read, [not isinstance(value, int) for value in every]

    def _hides_what_it_read(self, op: int) -> bool:
        """Whether an operation is an AMO whose result depends on a read not shown."""
        entry = self.ops[op]
        if entry.kind != "amo":
            return False
        assert entry.position is not None
        step = self.steps[entry.hart][entry.position]
        return not step.record.rd and not step.ins.name.startswith("amoswap")

    def _comes_between(
        self, op: int, wanted: Collection[int], waiting: Collection[int]
    ) -> bool:
        """Whether a store would part a load or an SC from another hart's store.

        That is the missing store which the load, or the LR of the SC, read.
        """
        made, hart = self.pending_ops.get(op, {}), self.ops[op].hart
        return any(
            a in made and source not in waiting
            for reader in wanted
            if reader in waiting and self.ops[reader].hart != hart
            for sources in (self.forwarded.get(reader), self.reserved.get(reader))
            for a, source in (sources or {}).items()
        )

    def _ways(
        self, op: int, held: Mapping[int, _Held], waiting: Collection[int]
    ) -> list[tuple[Mapping[int, _Held], bool]]:
        """Return what the location can hold if an operation comes next.

        ``held`` is what is known of that so far, and ``waiting`` are the stores to
        come.  The operation must have read what the location holds.  This may show what
        a store wrote, in more than one way.  With each comes whether it depends on a
        byte that is tied to another one.
        """
        entry, tied = self.ops[op], False
        sources: Mapping[int, int | None] = self.forwarded.get(op, {})
        if entry.kind == "amo":
            made = self.pending_ops[op]
            sources, written = dict.fromkeys(made), made.values()
            assert entry.position is not None
            step = self.steps[entry.hart][entry.position]
            if not step.record.rd and _are_known(written):
                name, operand = step.ins.name, step.operand
                fitting = [
                    any(ties)
                    for read, ties in self._inputs(op, held)
                    if _amo_can_write(name, read, operand, written)
                ]
                if not fitting:
                    return []
                tied = fitting[0]
        ways = [(held, tied)]
        for a, source in sources.items():
            byte = entry.loaded.get(a)
            # A load that comes before its source has that store's value, which _find
            # compared.  It cannot come before an AMO that it reads.
            if a in held and byte is not None and source not in waiting:
                ways = [
                    (way if after is held[a] else {**way, a: after}, tied or unsure)
                    for way, tied in ways
                    for after, unsure in _reads(held[a], byte)
                ]
        return ways

    def _bad_order(self, wanted: Sequence[int], group: Collection[int]) -> None:
        """Report operations that no order of a group of missing stores explains."""
        # Any operation on a path between the group's can be why there is no order.
        ways = list(self._other_sources(self.graph.between(group)))
        op, *others = wanted
        if not others and self.ops[op].kind == "amo" and self._bad_amo(op, ways):
            return
        names = ", ".join(f"{self.ops[op].name} {self.ops[op].text}" for op in wanted)
        self._fail(
            "global memory order",
            "missing stores",
            f"no order of the stores that are not in the log explains {names}",
            *((op, "before or after") for op in wanted),
            ways=ways,
        )

    def _bad_amo(self, op: int, ways: Iterable[_Fact]) -> bool:
        """Report a missing AMO that no order explains, if one store tells why."""
        entry = self.ops[op]
        assert entry.position is not None
        step, first = self.steps[entry.hart][entry.position], min(self.pending_ops[op])
        # The newest value that the location held for certain before the AMO, and
        # every one that it had at some time.
        newest, values = [], []
        for address in range(first, first + step.ins.size):
            cell, logged = self.memory.cells[address], self.memory.logged(address)
            own = [
                i
                for i, other in enumerate(cell.ops[logged:], start=logged)
                if other is not None
                and other < op
                and self.ops[other].hart == entry.hart
            ]
            newest.append(max(own, default=logged - 1))
            others = (i for i, other in enumerate(cell.ops) if other != op)
            values.append(_either(map(cell.value, others)))
        if step.record.rd:
            value = step.record.rd_value & ((1 << 8 * step.ins.size) - 1)
            if self._amo_read_older(step, op, first, tuple(newest), value, ways):
                return True
            if _agrees(values, value.to_bytes(step.ins.size, "little")):
                return False
            self._amo_read_unknown(step, op, first, value, ways)
            return True
        written = self._event(op).bytes.values()
        if _amo_can_write(step.ins.name, values, step.operand, written):
            return False
        self._fail(
            "atomicity",
            "AMO result",
            f"{step.name} {step.ins.name} {first:#x} wrote {_join(written):#x}, which no"
            " value of the location gives",
            (op, "wrote"),
            ways=ways,
        )
        return True

    def _sc(
        self,
        step: _Step,
        op: int,
        pair: _Reservation | None,
        unplaced: _Step | None,
        order: _ProgramOrder,
    ) -> None:
        """Check that a successful SC has an LR in its block."""
        event = self._event(op)
        text = f"{step.name} {step.ins.name} succeeded"
        if pair is None:
            ways: list[_Fact] = []
            if unplaced is not None:
                # The LR read somewhere in the block, and most likely what the SC wrote.
                size, first = unplaced.ins.size, min(event.bytes)
                block = first // BLOCK_BYTES * BLOCK_BYTES
                places = range(block, block + BLOCK_BYTES, size)
                ways = [
                    _based(unplaced, place)
                    for place in sorted(places, key=lambda place: place != first)
                ]
            self._fail(
                "atomicity",
                "SC without LR",
                f"{text} without a reservation",
                (op, "no reservation"),
                ways=ways,
            )
            return
        if {a // BLOCK_BYTES for a in event.bytes} != {pair.first // BLOCK_BYTES}:
            self._fail(
                "atomicity",
                "reservation set",
                f"{text} outside the reservation set of {self.ops[pair.op].name}",
                (pair.op, "LR/SC"),
                (op, "outside"),
            )
            return
        self.paired[op] = pair.op
        order.pairs.append((step, op, pair))

    def _check_pair(
        self, step: _Step, op: int, pair: _Reservation, newest: _Index
    ) -> None:
        """Check the atomicity axiom for an SC and the LR before it.

        ``newest`` has the newest index of each byte that the LR may have read.
        """
        event, hart = self._event(op), step.record.hart

        def broken(other: int, rule: str, relation: str) -> bool:
            """Report another hart's store that came between the pair.

            If the log does not order it against the SC, it must follow the SC.
            """
            store = self._event(other)
            if store.ev == "cmo" or store.hart == hart:
                return False
            if other in self.pending_ops or not self._are_ordered(event, store):
                self.graph.edge(op, other, "LR/SC")
                return False
            if store.n >= event.n:
                return False
            self._fail(
                "atomicity",
                rule,
                f"{step.name} {step.ins.name} succeeded although"
                f" {self.ops[other].name} {self.ops[other].text}"
                f" came after the read of {self.ops[pair.op].name}",
                (pair.op, relation),
                (other, "co" if relation == "fr" else "visible before"),
                (op, "LR/SC"),
            )
            return True

        for address, low, high in zip(itertools.count(pair.first), pair.oldest, newest):
            stores = self.memory.cells[address].ops
            source = stores[low]
            if source is not None:
                # The store that the LR read precedes the SC, also one of its own hart.
                if self.ops[source].hart == hart:
                    self.graph.edge(source, op, "LR/SC")
                if source in self.pending_ops:
                    self.reserved[op][address] = source
                    continue
            # The first of the log's other stores to the byte precedes the rest of them,
            # and so does each hart's first one that is not in the log.
            logged = range(high + 1, self.memory.logged(address))
            later = (i for i in logged if self._is_others_store(address, i, hart))
            for entry in (*itertools.islice(later, 1), *self._first_missing(address)):
                other = stores[entry]
                if other is not None and broken(other, "LR/SC", "fr"):
                    return
        if pair.sample is None or not self.options.reserve_sector:
            return
        for other in self.by_sector[pair.first // SECTOR_BYTES]:
            store = self._event(other)
            if store.hart == NO_HART or store.ver <= pair.sample.v1:
                continue
            if broken(other, "reservation set", "sampled before"):
                return

    def _is_others_store(self, address: int, entry: int, hart: int) -> bool:
        """Whether an entry of a byte is from a store that a hart did not make."""
        op = self.memory.cells[address].ops[entry]
        assert op is not None
        return self.ops[op].hart != hart and self.ops[op].kind != "cmo"

    def _are_ordered(self, event: Event, other: Event) -> bool:
        """Whether the log gives the order of two stores.

        It does for stores with a common byte, and with the visibility rule for those
        that became visible at different times.
        """
        if self.options.visibility and event.t != other.t:
            return True
        return not event.bytes.keys().isdisjoint(other.bytes)

    def _around(self, address: int, sc: int, floor: int) -> tuple[int, int]:
        """Return the oldest and the newest logged entry that an SC leaves to its LR.

        These are the last store of another hart that certainly precedes the SC, or
        ``floor`` if there is none after that, and the last entry that may precede it.
        """
        event, last = self._event(sc), self.memory.logged(address) - 1
        ops, hart = self.memory.cells[address].ops, self.ops[sc].hart

        def store(index: int) -> Event:
            op = ops[index]
            assert op is not None
            return self._event(op)

        def ordered(index: int) -> bool:
            # An SC that the log lacks follows all of these.
            return sc in self.pending_ops or self._are_ordered(event, store(index))

        low = bisect_left(range(1, last + 1), event.n, key=lambda i: store(i).n)
        high = low
        while high < last and not ordered(high + 1):
            high += 1
        while low > floor:
            if self._is_others_store(address, low, hart) and ordered(low):
                return low, high
            low -= 1
        return floor, high

    def _sc_after(self, hart: int, position: int) -> int | None:
        """Return the store of the SC that succeeded after an LR, if there is one."""
        for later in range(position + 1, len(self.steps[hart])):
            step = self.steps[hart][later]
            if step.ins.kind in ("lr", "sc") and not step.record.trap:
                return next(iter(self.stores_of.get((hart, later), ())), None)
        return None

    # -- Following one hart --------------------------------------------------

    def _loads_by_tag(self, hart: int) -> dict[int, list[Event]]:
        """Return the events that may be each load's sample, by position.

        The events that name the load are its samples, and each must be its own.
        Otherwise any with its reorder-buffer tag between the retirement of the tag's
        previous owner and its own may be; a squashed instruction with the tag may
        have made some.  A load that forwarded inside the core has none.
        """
        tagged: defaultdict[int, list[Event]] = defaultdict(list)
        linked: defaultdict[int, list[Event]] = defaultdict(list)
        for event in self.events:
            if event.ev == "load" and event.hart == hart:
                if event.order is not None:
                    linked[event.order].append(event)
                elif event.tag is not None:
                    tagged[event.tag].append(event)
        found: dict[int, list[Event]] = {}
        retired: dict[int, int] = {}
        for position, step in enumerate(self.steps[hart]):
            record = step.record
            if record.order in linked:
                found[position] = linked[record.order]
            if record.tag is None or record.time is None:
                continue
            samples = tagged[record.tag]
            previous = retired.get(record.tag, -1)
            # A request made after the previous owner retired was also answered
            # after it, so earlier answers can be skipped.
            start = bisect_right(samples, previous, key=lambda event: event.t)
            end = bisect_right(samples, record.time, key=lambda event: event.t)
            own = [event for event in samples[start:end] if event.t0 > previous]
            if own:
                found.setdefault(position, own)
            retired[record.tag] = record.time
        return found

    def _answers(self, hart: int) -> dict[int, list[tuple[int, int, dict[int, int]]]]:
        """Return the data that a hart has read, by doubleword.

        Each entry is the time and number of an event and its bytes.  A load queue's
        cache holds a doubleword of such an answer.
        """
        found: defaultdict[int, list[tuple[int, int, dict[int, int]]]]
        found = defaultdict(list)
        for event in self.events:
            if event.hart != hart:
                continue
            if event.ev == "amo":
                data = _bytes(event.addr, event.mask, event.old)
            elif event.ev == "load" or event.ev == "read" and event.src == "ma":
                data = event.bytes
            else:
                continue
            for dword in {address // 8 for address in data}:
                found[dword].append((event.t, event.n, data))
        return found

    def _place_reads(self, hart: int) -> dict[int, list[Event]]:
        """Return page walks and instruction fetches by position in the stream.

        A walk or a fetch belongs to the instruction that the log names, or else comes
        after the instructions that had retired when it was issued.
        """
        steps = self.steps[hart]
        positions = {step.record.order: i for i, step in enumerate(steps)}
        times = [step.record.time for step in steps]
        timed = [time for time in times if time is not None]
        placed: defaultdict[int, list[Event]] = defaultdict(list)
        for event in self.events:
            if event.ev != "read" or event.hart != hart or event.src == "vmu":
                continue
            position = positions.get(event.order) if event.order is not None else None
            if position is None and event.src != "ma" and len(timed) == len(steps):
                position = bisect_left(timed, event.t0)
            if position is not None and position < len(steps):
                placed[position].append(event)
            else:
                self.report.counts["unattributed"] += 1
        return placed

    def _vector_reads(self, hart: int) -> dict[int, list[Event]]:
        """Return the reads of each vector load by position, cut to the load's bytes.

        A read that the log does not link to an instruction goes to the next load of
        its bytes.  That is certain only when there are as many reads as loads, because
        a load that forwards inside the core has no read.
        """
        positions: dict[int | None, int] = {}
        spans: dict[int, range] = {}
        by_sector: defaultdict[int, list[int]] = defaultdict(list)
        known = True
        for position, step in enumerate(self.steps[hart]):
            if step.ins.kind != "vload" or step.record.trap:
                continue
            if step.address is None or step.extent is None:
                known = False
            elif self._is_cached(step) and step.extent:
                positions[step.record.order] = position
                spans[position] = range(step.address, step.address + step.extent)
                last = spans[position][-1] // SECTOR_BYTES
                for sector in range(step.address // SECTOR_BYTES, last + 1):
                    by_sector[sector].append(position)
        found: defaultdict[int, list[Event]] = defaultdict(list)
        unlinked: defaultdict[tuple[int, int], list[Event]] = defaultdict(list)
        for event in self.events:
            if event.ev == "read" and event.src == "vmu" and event.hart == hart:
                if event.order in positions:
                    found[positions[event.order]].append(event)
                else:
                    unlinked[event.addr, event.mask].append(event)
        linked = set(found)
        for events in unlinked.values():
            loads = [
                position
                for position in by_sector[events[0].addr // SECTOR_BYTES]
                if position not in linked
                and any(address in spans[position] for address in events[0].bytes)
            ]
            if known and len(loads) == len(events):
                for position, event in zip(loads, events, strict=True):
                    found[position].append(event)
            else:
                self.report.counts["unattributed"] += len(events)
        for position, events in found.items():
            for i, event in enumerate(events):
                own = [a - event.addr for a in event.bytes if a in spans[position]]
                if not own:
                    step = self.steps[hart][position]
                    raise TraceError(
                        f"event {event.n}: the read names {step.name} {step.ins.name},"
                        " which does not access its bytes"
                    )
                events[i] = replace(event, mask=sum(1 << offset for offset in own))
        return found

    def _read_event(
        self,
        event: Event,
        position: int,
        name: str,
        order: _ProgramOrder | None,
        ins: Decoded | None = None,
    ) -> int:
        """Add a read whose sample is in the log, of an instruction if it has one."""
        first, _ = _runs(event.bytes)[0]
        text = f"read {first:#x}={_join(event.bytes.values()):#x}"
        op = self._new_op(
            _Op(event.hart, event.src, name, text, event, position, event.bytes)
        )
        if order is not None:
            assert ins is not None
            order.add(op, "R", ins, self._blocks(event.bytes))
        for start, size in _runs(event.bytes):
            value = _join(event.bytes[start + i] for i in range(size))
            found = self._find_sampled(op, start, size, value, event, order)
            if found is not None:
                self._order_read(op, start, found, order)
            elif order is not None and self._was_held(event):
                self._bad_load(order, op, start, size, value)
        return op

    def _fetch(self, step: _Step, position: int, order: _ProgramOrder) -> list[int]:
        """Add the fetch of an instruction whose bytes some store wrote."""
        record = step.record
        length = 4 if record.insn & 3 == 3 else 2
        fetches = []
        for offset in range(0, length, 2):
            first = record.pc + offset
            if all(len(self.memory.cells[a].ops) == 1 for a in (first, first + 1)):
                continue
            value = record.insn >> 8 * offset & 0xFFFF
            text = f"fetch {first:#x}={value:#x}"
            name = f"{step.name}:fetch"
            loaded = _split(first, 2, value)
            op = self._new_op(
                _Op(record.hart, "if", name, text, None, position, loaded)
            )
            self.graph.edge(order.fetches, op)
            found = self._find_sampled(op, first, 2, value, None, None)
            if found is None:
                self._fail(
                    "load value",
                    "unknown value",
                    f"{name} {text}, which the location never held",
                    (op, "rf"),
                )
            else:
                self._order_read(op, first, found, None)
            fetches.append(op)
        self.report.counts["fetches of stored code"] += bool(fetches)
        return fetches

    def _written(self, step: _Step, stores: Iterable[int]) -> dict[int, _Value]:
        """Return the bytes that an instruction is known to have written."""
        if step.vague:
            return {a: None for op in stores for a in self._event(op).bytes}
        if step.ins.kind == "cmo":
            return {}
        return {a: b for _, made in self._expected(step) for a, b in made.items()}

    def _without_a_read(
        self,
        time: int,
        span: range,
        observed: int | None,
        own_reads: Sequence[Event],
        wrote: Mapping[int, _Value] | None,
        answers: Mapping[int, Sequence[tuple[int, int, dict[int, int]]]],
    ) -> bool:
        """Whether a load could have its value from somewhere else than its own reads.

        A load forwards from an older store of its hart, or hits the load queue's
        cache, which holds the whole doubleword of an earlier read.  The log has
        only the bytes that a read used, so another byte of its doubleword could be
        anything.  Where the stream does not give the value, any such source could.
        """
        if wrote is None:
            return True
        mine = {event.n for event in own_reads}
        for i, address in enumerate(span):
            byte = None if observed is None else observed >> 8 * i & 0xFF
            if address in wrote and (byte is None or _may_be(wrote[address], byte)):
                continue
            if any(
                t <= time
                and n not in mine
                and (byte is None or data.get(address, byte) == byte)
                for t, n, data in answers.get(address // 8, ())
            ):
                continue
            return False
        return True

    def _bad_read(
        self,
        step: _Step,
        text: str,
        sample: Event | None,
        ways: Iterable[_Fact] = (),
    ) -> None:
        """Report a load that no read of its own and no other source explains."""
        cycle: list[tuple[int | str, str]] = [(step.name, "rf")]
        if sample is not None:
            cycle.append((f"sample n{sample.n}", "differs"))
        what = f"{step.name} {step.ins.name}"
        if step.address is not None:
            what += f" {step.address:#x}"
        self._fail("load value", "sample", what + text, *cycle, ways=ways)

    def _place_load(self, step: _Step, samples: Sequence[Event]) -> None:
        """Look for the address of a load among the bytes that all its samples have."""
        size, returned = step.ins.size, _returned(step)
        common = set.intersection(*(set(sample.bytes) for sample in samples))
        places = [a for a in common if common.issuperset(range(a, a + size))]
        places.sort(key=lambda place: (place % size, place))
        fitting = [
            place
            for place in places
            if returned is None
            or all(
                returned == _join(sample.bytes[place + i] for i in range(size))
                for sample in samples
            )
        ]
        # Without one that fits, the first shows what is wrong.
        self._bad_read(
            step,
            f", but its sample n{samples[-1].n} is of other bytes",
            samples[-1],
            [_based(step, a) for a in fitting or places[:1]],
        )

    def _load(
        self,
        step: _Step,
        position: int,
        candidates: Sequence[Event],
        order: _ProgramOrder,
        wrote: Mapping[int, _Value] | None,
        answers: Mapping[int, Sequence[tuple[int, int, dict[int, int]]]],
    ) -> list[tuple[int, _Found | None]]:
        """Add a scalar load or LR: its operations and what they may have returned."""
        ins, record, address = step.ins, step.record, step.address
        named = bool(candidates) and candidates[0].order is not None
        if address is None and named:
            self._place_load(step, candidates)
        if address is None:
            self.report.counts["loads without an address"] += 1
            return []
        if not self._is_cached(step) and not named:
            return []
        observed = _returned(step)
        if observed is not None:
            extended = _signed(observed, 8 * ins.size) if ins.signed else observed
            if extended & (1 << 64) - 1 != record.rd_value:
                self._fail(
                    "load value",
                    "extension",
                    f"{step.name} {ins.name} returned {record.rd_value:#x}",
                    (step.name, "rf"),
                )
        span = range(address, address + ins.size)
        sample = None
        covering = [s for s in candidates if set(span) <= set(s.bytes)]
        values = [_join(s.bytes[a] for a in span) for s in covering]
        agreeing = [
            s
            for s, value in zip(covering, values, strict=True)
            if observed in (None, value)
        ]
        if observed is None and not named and covering:
            # Without a result, use the reads with the tag only if they agree
            # with each other and with the hart's own stores.
            pairs = zip(span, values[0].to_bytes(ins.size, "little"), strict=True)
            if (
                len(set(values)) > 1
                or wrote is None
                or not all(_may_be(wrote.get(a, b), b) for a, b in pairs)
            ):
                agreeing = []
        # A load with a tag and a time has its value from a read of its own, or from
        # a store or an earlier read of its hart.  A load to x0 shows its access only
        # by a read mask.  A log that ends early lacks the reads of the loads that
        # retired later.
        time = record.time if record.tag is not None else None
        if time is not None and not self.options.complete and time >= self.end:
            time = None
        returned = "" if observed is None else f" returned {record.rd_value:#x}"
        # Every read that names the load must be its own: with its bytes, and with the
        # tag and the value that the record shows, or else those of the other reads.
        wrong: tuple[Event, str] | None = None
        if named:
            expected = values[-1] if observed is None and covering else observed
            tags = [record.tag, *(read.tag for read in candidates)]
            tag = next((tag for tag in tags if tag is not None), None)
            for read in candidates:
                if not _same_tag(read, tag):
                    text = f"but its sample n{read.n} has tag {read.tag}, not {tag}"
                elif not set(span) <= set(read.bytes):
                    text = f"but its sample n{read.n} is of other bytes"
                elif expected not in (None, _join(read.bytes[a] for a in span)):
                    text = f"unlike its sample n{read.n}"
                else:
                    continue
                wrong = read, text
                break
        if wrong is not None:
            self._bad_read(step, f"{returned}, {wrong[1]}", wrong[0])
        elif agreeing:
            sample = agreeing[-1]
            observed = _join(sample.bytes[a] for a in span)
        elif (
            time is not None
            and (ins.rd or record.read_mask)
            and not (observed is None and covering)
            and not self._without_a_read(time, span, observed, covering, wrote, answers)
        ):
            sources = covering or candidates
            last = sources[-1] if sources else None
            if last is None:
                text = f"{returned}, with no sample and no earlier source"
            elif covering:
                text = f"{returned}, unlike its sample n{last.n}"
            else:
                text = f"{returned}, but its sample n{last.n} is of other bytes"
            wanted = _split(address, ins.size, observed)
            ways = self._suppliers(record.hart, position, wanted)
            self._bad_read(step, text, last, ways)
        elif covering:
            self.report.counts["loads without their sample"] += 1
        accesses = [(address, ins.size)]
        if address % ins.size:
            # The bytes of a misaligned access are separate operations.
            accesses = [(address + i, 1) for i in range(ins.size)]
        # Where a vector store of unknown extent may have supplied some of the bytes,
        # nothing follows from their value.
        vague = wrote is None or not self.loose[record.hart].isdisjoint(span)
        sc = self._sc_after(record.hart, position) if ins.kind == "lr" else None
        result: list[tuple[int, _Found | None]] = []
        for piece, (first, size) in enumerate(accesses):
            value = None
            text = f"{ins.name} {first:#x}"
            if observed is not None:
                value = observed >> 8 * (first - address) & ((1 << 8 * size) - 1)
                text += f"={value:#x}"
            name = step.name + (f".{piece}" if len(accesses) > 1 else "")
            loaded = _split(first, size, value)
            op = self._new_op(
                _Op(record.hart, ins.kind, name, text, sample, position, loaded)
            )
            order.add(op, "R", ins, self._blocks(range(first, first + size)))
            found = None
            if not vague:
                found = self._find_sampled(op, first, size, value, sample, order, sc)
            if found is not None:
                self._order_read(op, first, found, order)
            elif value is not None and not vague:
                self._bad_load(order, op, first, size, value)
            result.append((op, found))
        return result

    def _follow(self, hart: int) -> None:
        """Go through one hart's instructions in program order."""
        order, counts = _ProgramOrder(self.graph), self.report.counts
        samples, reads = self._loads_by_tag(hart), self._place_reads(hart)
        vector_reads, answers = self._vector_reads(hart), self._answers(hart)
        # What the earlier instructions wrote, or None once a store's bytes are
        # unknown.  In a complete log a vector store of unknown extent can only have
        # made the writes with no certain source.  These are their bytes, except those
        # that already have an unknown value.
        wrote: dict[int, _Value] | None = {}
        loose = set(self.loose[hart])
        # The last LR that no SC has used, and one whose address is not known.
        pair: _Reservation | None = None
        unplaced: _Step | None = None
        for position, step in enumerate(self.steps[hart]):
            record, ins = step.record, step.ins
            counts["instructions"] += 1
            for event in reads.get(position, ()):
                op = self._read_event(event, position, f"{step.name}:{event.src}", None)
                chain = order.walks if event.src == "ptw" else order.fetches
                self.graph.edge(chain, op)
                counts["page walks" if event.src == "ptw" else "fetch reads"] += 1
            stores = self.stores_of.get((hart, position), [])
            if step.vague and not self.options.complete:
                wrote = None
            if wrote is not None:
                written = self._written(step, stores)
                wrote.update(written)
                loose |= written.keys() & self.loose[hart]
                if step.vague:
                    wrote.update(dict.fromkeys(loose))
                    loose.clear()
            if record.trap:
                continue
            fetches = self._fetch(step, position, order)
            loads: list[int] = []
            for op in stores:
                self._store(order, step, op)
            match ins.kind:
                case "load" | "lr":
                    accesses = self._load(
                        step,
                        position,
                        samples.get(position, ()),
                        order,
                        wrote,
                        answers,
                    )
                    loads = [op for op, _ in accesses]
                    if ins.kind == "lr":
                        pair, unplaced = None, step if step.address is None else None
                    if ins.kind == "lr" and accesses and step.address is not None:
                        op, found = accesses[0]
                        pair = _Reservation(
                            op,
                            step.address,
                            ins.size,
                            found[0] if found else (),
                            self.ops[op].event,
                        )
                case "vload":
                    left = step.extent
                    for piece, event in enumerate(vector_reads.get(position, ())):
                        name = f"{step.name}.{piece}"
                        loads.append(
                            self._read_event(event, position, name, order, ins)
                        )
                        left = left and max(0, left - len(event.bytes))
                    counts["vector loads without every sample"] += left != 0
                case "amo" if stores:
                    self._amo(step, stores[0])
                case "sc":
                    if stores:
                        self._sc(step, stores[0], pair, unplaced, order)
                        if pair is not None:
                            self.graph.edge(pair.op, stores[0], "LR/SC")
                    counts["SC successes" if stores else "SC failures"] += 1
                    pair = unplaced = None
                case "fence":
                    order.fence(ins)
                case "fence.i" | "sfence.vma":
                    order.barrier(ins.kind)
                case "branch":
                    order.later_stores(ins.sources, "ctrl")
            for fetch in fetches:
                for op in (*stores, *loads):
                    self.graph.edge(fetch, op, "fetch")
            if stores or loads:
                counts["stores" if stores else "loads"] += 1
                order.later_stores((ins.base,), "addr")
            sources: Iterable[int | None] = ()
            if ins.kind in ("load", "lr"):
                sources = loads
            elif ins.kind in ("amo", "sc"):
                sources = stores
            elif ins.kind == "alu":
                sources = [order.depends[source] for source in ins.sources]
            order.result(ins.rd, sources)
            if ins.kind == "other":
                # It may have written a floating-point register instead.
                order.result(FP + ins.rd, ())
            if record.rd != ins.rd:
                order.result(record.rd, ())
        self._look_back(order)

    # -- Agents outside the harts, and the verdict ---------------------------

    def _order_devices(self) -> None:
        """Order a device's accesses: one had finished before the next was issued."""
        accesses: list[tuple[Event, int]] = [
            (event, op)
            for op in self.written[NO_HART]
            if (event := self.ops[op].event) is not None
        ]
        for event in self.events:
            if event.ev == "read" and event.src == "dma" and event.hart == NO_HART:
                op = self._read_event(event, 0, f"dma:n{event.n}", None)
                accesses.append((event, op))
        self.report.counts["DMA accesses"] += len(accesses)
        accesses.sort(key=lambda access: access[0].t)
        finished: list[int] = []
        last: int | None = None
        for _, op in accesses:
            last = self.graph.chain(last, op, "DMA order")
            finished.append(last)
        for event, op in accesses:
            before = bisect_left(accesses, event.t0, key=lambda access: access[0].t)
            if before:
                self.graph.edge(finished[before - 1], op)

    def _time(self, op: int) -> int:
        """Return the time at which a store became visible."""
        event = self.ops[op].event
        return event.t if event is not None else 0

    def _check_global_order(self) -> bool:
        """Look for a cycle, first without and then with the logged store order.

        Return whether there is none.

        A store that is not in the log had not become visible when the log ended, so
        it follows every logged one, with the logged order or without it.  Stores
        that became visible at the same time have no order, because the simulator
        decides which of them the log lists first.
        """
        rule = "cycle"
        cycle = self.graph.cycle()
        if cycle is None and self.pending_ops:
            logged: int | None = None
            for op in self.visible:
                if op in self.pending_ops:
                    self.graph.edge(logged, op)
                else:
                    logged = self.graph.chain(logged, op, "visible before")
            cycle = self.graph.cycle()
        if cycle is None and self.options.visibility:
            rule = "visibility"
            last: int | None = None
            for _, together in itertools.groupby(self.visible, self._time):
                stores = list(together)
                for op in stores:
                    self.graph.edge(last, op)
                for op in stores:
                    last = self.graph.chain(last, op, "visible before")
            cycle = self.graph.cycle()
        if cycle is None:
            return True
        # Start at the first instruction of the lowest hart.
        keys = [
            (op.hart == NO_HART, op.hart, op.position or 0, node)
            for node, op in ((node, self.ops[node]) for node, _ in cycle)
        ]
        first = keys.index(min(keys))
        cycle = cycle[first:] + cycle[:first]
        text = "".join(
            f"{self.ops[op].name} {self.ops[op].text} --{relation}--> "
            for op, relation in cycle
        )
        self._fail(
            "global memory order", rule, text + self.ops[cycle[0][0]].name, *cycle
        )
        return False


def check(
    streams: Mapping[int, Sequence[Retired]],
    events: Sequence[Event],
    options: Options | None = None,
) -> Report:
    """Check one recorded execution: a stream per hart and the event log.

    Without any stream this checks only that the log agrees with itself.  The first
    values of the registers matter where they give the address of an access.  Each
    check of the execution with some of them tells which others may mend it, until
    one accepts it or none is left to try.
    """
    chosen = options or Options()
    first: Report | None = None
    makes: dict[Hashable, bool] = {}
    # A vector access has the bytes of at most eight registers.
    vector_bytes = 8 * (chosen.vector_register_bits // 8)
    starts = _shown(streams)
    addresses = _find_addresses(streams, vector_bytes, next(starts))
    todo: list[tuple[_Known, tuple[_Fact, ...]]] = [(addresses.known, ())]
    for _ in range(_CHECKS):
        known, tried = todo.pop()
        state = streams, events, chosen, addresses, known, tried, makes
        checker, learned = _Checker(*state), 0
        report = checker.run()
        # A read that came to be judged before another one showed an initial value may
        # not be allowed with that value.
        while report.accepted and len(checker.initial) > learned:
            learned = len(checker.initial)
            checker = _Checker(*state, checker)
            report = checker.run()
        if report.accepted:
            return report
        choices, hopeless = checker.next_facts()
        if hopeless:
            # Follow it once, for a report without what a register would explain.
            choices = choices[:1] if first is None else []
        following = [
            {**known, **more} if more is not None else None
            for more in (_learn(known, facts, addresses.shared) for facts in choices)
        ]
        if not any(following):
            first = first or report
        # What one check covers, the ones after it need not try again.
        for i, more in reversed(list(enumerate(following))):
            if more is not None:
                todo.append((more, (*tried, *itertools.chain(*choices[:i]))))
        if not todo:
            shown = next(starts, None)
            if shown is None:
                assert first is not None
                return first
            addresses = _find_addresses(streams, vector_bytes, shown)
            todo.append((addresses.known, ()))
    raise TraceError(
        "too many instructions have an address that neither their record nor the"
        " stream gives"
    )


def _lines(path: Path) -> list[str]:
    """Return the lines of a trace file, which is UTF-8 text."""
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError as error:
        raise TraceError(f"{path}: {error}") from error


def main(arguments: Sequence[str] | None = None) -> int:
    """Check trace files.  Return 0 if accepted, 1 if rejected, 2 if it cannot tell."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--rvfi",
        type=Path,
        action="append",
        required=True,
        help="a hart's RVFI records, one JSON object per line; hart 0 first",
    )
    parser.add_argument(
        "--events",
        type=Path,
        action="append",
        required=True,
        help="a memory event log from frost_smp_trace.sv",
    )
    parser.add_argument(
        "--rvwmo-only",
        action="store_true",
        help="do not use the logged order of visible stores",
    )
    parser.add_argument(
        "--incomplete",
        action="store_true",
        help="the log may end before every store is visible",
    )
    parser.add_argument(
        "--home-line-bytes",
        type=int,
        choices=(32, 64),
        help="the bytes of a home line, in place of what the log gives",
    )
    parser.add_argument(
        "--raw-inval",
        action="store_true",
        help="expect raw invalidates in synthetic traces",
    )
    chosen = parser.parse_args(arguments)
    options = Options(
        visibility=not chosen.rvwmo_only,
        reserve_sector=not chosen.rvwmo_only,
        complete=not chosen.incomplete,
        line_bytes=chosen.home_line_bytes,
        inval_as_flush=not chosen.raw_inval,
    )
    try:
        streams = {
            hart: read_rvfi(_lines(path), hart) for hart, path in enumerate(chosen.rvfi)
        }
        lines = [line for path in chosen.events for line in _lines(path)]
        report = check(streams, read_events(lines), options)
    except (OSError, TraceError) as error:
        print(f"unreadable trace: {error}", file=sys.stderr)
        return 2
    print(report.text())
    return 0 if report.accepted else 1


if __name__ == "__main__":
    sys.exit(main())
