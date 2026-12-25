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

"""Litmus programs: the RISC-V litmus text form, its parser and its encoder.

A test is written in the text form that herd7 reads: a name line, the initial
state between braces, one column of instructions per hart and a condition on the
final state.  Tests of the base ISA therefore go to herd7 unchanged, and the parser
reads the tests of the public litmus-tests-riscv collection.  Those also use
load-acquire and store-release forms such as ``lw.aq`` and ``sw.rl``, which have no
encoding here.

Some events have no herd7 syntax.  These instructions and columns extend it:

* ``cbo.zero``, ``cbo.clean``, ``cbo.flush``, ``cbo.inval``, ``sfence.vma``,
  ``vsetivli``, ``vmv.v.i``, ``vle32.v`` and ``vse32.v`` keep their assembly
  spelling.
* ``ifetch rd,off(rs1)`` is the implicit fetch of the instruction word at that
  address, and ``ptw rd,off(rs1)`` the implicit page-walk read of that page-table
  entry.  The destination receives the word that the implicit read returned.
* ``ncread rd,off(rs1)`` is a load that reads main memory without looking in the
  coherent caches.
* A column named ``D<n>`` is a device.  It performs its accesses one at a time, in
  the order of its column.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Every named location starts its own cache block, in its own 256-byte slot.
BLOCK_BYTES = 64
DATA_BASE = 0x8001_0000
DATA_STRIDE = 0x100
# Each hart's program has its own page.
CODE_BASE = 0x8000_0000
CODE_STRIDE = 0x1000

VECTOR_REGISTER = 64

LOADS = {
    "lb": (1, True),
    "lbu": (1, False),
    "lh": (2, True),
    "lhu": (2, False),
    "lw": (4, True),
    "lwu": (4, False),
    "ld": (8, True),
}
STORES = {"sb": 1, "sh": 2, "sw": 4, "sd": 8}
AMO_FUNCTIONS = {
    "amoadd": 0x00,
    "amoswap": 0x01,
    "amoxor": 0x04,
    "amoor": 0x08,
    "amoand": 0x0C,
    "amomin": 0x10,
    "amomax": 0x14,
    "amominu": 0x18,
    "amomaxu": 0x1C,
}
REGISTER_OPS = {
    "add": (0x00, 0),
    "sub": (0x20, 0),
    "xor": (0x00, 4),
    "or": (0x00, 6),
    "and": (0x00, 7),
}
IMMEDIATE_OPS = {"addi": 0, "slli": 1, "xori": 4, "ori": 6, "andi": 7}
BRANCHES = {"beq": 0, "bne": 1}
CACHE_OPS = {"cbo.inval": 0, "cbo.clean": 1, "cbo.flush": 2, "cbo.zero": 4}
IMPLICIT_READS = ("ifetch", "ptw")
ABI_NAMES = (
    "zero ra sp gp tp t0 t1 t2 s0 s1 a0 a1 a2 a3 a4 a5 a6 a7"
    " s2 s3 s4 s5 s6 s7 s8 s9 s10 s11 t3 t4 t5 t6"
).split()
WIDTHS = {"w": 4, "d": 8}


class LitmusError(ValueError):
    """The text of a litmus test is malformed or uses an unknown instruction."""


@dataclass(frozen=True)
class Ins:
    """One instruction of a litmus program."""

    name: str
    rd: int = 0
    rs1: int = 0
    rs2: int = 0
    imm: int = 0
    aq: bool = False
    rl: bool = False
    pred: str = ""
    succ: str = ""
    target: str = ""
    text: str = ""

    @property
    def is_amo(self) -> bool:
        """Whether the instruction is an AMO."""
        return self.name.partition(".")[0] in AMO_FUNCTIONS

    @property
    def size(self) -> int:
        """Return the bytes that one scalar access covers, or zero."""
        if self.name in LOADS:
            return LOADS[self.name][0]
        if self.name in STORES:
            return STORES[self.name]
        if self.is_amo or self.name.startswith(("lr.", "sc.")):
            return WIDTHS[self.name.rpartition(".")[2]]
        if self.name in (*IMPLICIT_READS, "ncread", "vle32.v", "vse32.v"):
            return 4
        return 0

    @property
    def signed(self) -> bool:
        """Whether a narrow load extends its sign.  A vector element does not."""
        if self.name in LOADS:
            return LOADS[self.name][1]
        return self.name != "vle32.v"


@dataclass(frozen=True)
class Program:
    """A parsed litmus test."""

    name: str
    # One instruction tuple per column, and the columns that are devices.
    agents: tuple[tuple[Ins, ...], ...]
    devices: frozenset[int]
    labels: tuple[dict[str, int], ...]
    # Initial registers per column, and initial memory as address to byte.
    registers: tuple[dict[int, int], ...]
    memory: dict[int, int]
    # The address and access size of each named location.
    locations: dict[str, tuple[int, int]]
    # The (observed name, value) pairs of a final condition that is a conjunction.
    # Empty for any other condition.
    condition: tuple[tuple[str, int], ...]
    # The values that a herd7 ``filter`` clause requires of every listed state.
    required: tuple[tuple[str, int], ...]
    source: str

    @property
    def is_base_isa(self) -> bool:
        """Whether herd7 can read the program and gives its RVWMO outcomes.

        herd7 reads ``fence.i`` but gives it no effect.
        """
        extended = (*CACHE_OPS, *IMPLICIT_READS, "ncread", "sfence.vma", "fence.i")
        return not self.devices and not any(
            ins.name in extended or ins.name.startswith("v")
            for agent in self.agents
            for ins in agent
        )


def register(text: str) -> int:
    """Return the number of an ``x`` or ``v`` register, by either of its names."""
    if text in ABI_NAMES:
        return ABI_NAMES.index(text)
    match = re.fullmatch(r"([xv])(\d+)", text.strip())
    if match is None or int(match[2]) > 31:
        raise LitmusError(f"not a register: {text!r}")
    return int(match[2]) + (VECTOR_REGISTER if match[1] == "v" else 0)


def canonical(name: str) -> str:
    """Return an observed name with its register written as ``x<n>``."""
    agent, colon, rest = name.partition(":")
    return f"{agent}:x{ABI_NAMES.index(rest)}" if colon and rest in ABI_NAMES else name


def _memory_operand(text: str) -> tuple[int, int]:
    match = re.fullmatch(r"(-?\d*)\((\w+)\)", text.strip())
    if match is None:
        raise LitmusError(f"not a memory operand: {text!r}")
    return int(match[1] or 0), register(match[2])


def parse_instruction(text: str) -> Ins:
    """Parse one instruction in assembly or herd7 spelling.

    >>> parse_instruction("amoswap.w.aq.rl x5,x6,(x7)").rl
    True
    """
    text = " ".join(text.split())
    mnemonic, _, rest = text.partition(" ")
    operands = [part.strip() for part in rest.split(",")] if rest else []
    ordering = re.search(r"((?:\.aq)?(?:\.rl)?|\.aqrl)$", mnemonic)
    suffix = ordering[1] if ordering else ""
    name = mnemonic.removesuffix(suffix) if suffix else mnemonic
    aq, rl = ".aq" in suffix, suffix.endswith("rl")
    try:
        if name in LOADS or name in (*IMPLICIT_READS, "ncread"):
            imm, base = _memory_operand(operands[1])
            rd = register(operands[0])
            return Ins(name, rd=rd, rs1=base, imm=imm, aq=aq, rl=rl, text=text)
        if name in STORES:
            imm, base = _memory_operand(operands[1])
            rs2 = register(operands[0])
            return Ins(name, rs1=base, rs2=rs2, imm=imm, aq=aq, rl=rl, text=text)
        if name == "li":
            rd = register(operands[0])
            return Ins("addi", rd=rd, imm=int(operands[1], 0), text=text)
        if name in REGISTER_OPS:
            rd, rs1, rs2 = (register(operand) for operand in operands)
            return Ins(name, rd=rd, rs1=rs1, rs2=rs2, text=text)
        if name in IMMEDIATE_OPS:
            rd, rs1 = register(operands[0]), register(operands[1])
            return Ins(name, rd=rd, rs1=rs1, imm=int(operands[2], 0), text=text)
        if name in BRANCHES:
            rs1, rs2 = register(operands[0]), register(operands[1])
            return Ins(name, rs1=rs1, rs2=rs2, target=operands[2], text=text)
        if name.partition(".")[0] in AMO_FUNCTIONS and name[-1] in WIDTHS:
            _, base = _memory_operand(operands[2])
            rd, rs2 = register(operands[0]), register(operands[1])
            return Ins(name, rd=rd, rs1=base, rs2=rs2, aq=aq, rl=rl, text=text)
        if name in ("lr.w", "lr.d"):
            _, base = _memory_operand(operands[1])
            return Ins(
                name, rd=register(operands[0]), rs1=base, aq=aq, rl=rl, text=text
            )
        if name in ("sc.w", "sc.d"):
            _, base = _memory_operand(operands[2])
            rd, rs2 = register(operands[0]), register(operands[1])
            return Ins(name, rd=rd, rs1=base, rs2=rs2, aq=aq, rl=rl, text=text)
        if name in CACHE_OPS:
            _, base = _memory_operand(operands[0])
            return Ins(name, rs1=base, text=text)
        if name == "fence":
            pred, succ = operands if operands else ("iorw", "iorw")
            if not set(pred) <= set("iorw") or not set(succ) <= set("iorw"):
                raise LitmusError(f"unknown fence sets: {text!r}")
            return Ins(name, pred=pred, succ=succ, text=text)
        if name in ("fence.tso", "fence.i", "sfence.vma") and not operands:
            return Ins(name, text=text)
        if name == "vsetivli":
            if operands[2:] != ["e32", "m1", "ta", "ma"] or operands[0] != "x0":
                raise LitmusError(f"only x0,<n>,e32,m1,ta,ma is supported: {text!r}")
            return Ins(name, imm=int(operands[1]), text=text)
        if name == "vmv.v.i":
            return Ins(name, rd=register(operands[0]), imm=int(operands[1]), text=text)
        if name in ("vle32.v", "vse32.v"):
            _, base = _memory_operand(operands[1])
            vector = register(operands[0])
            if name == "vle32.v":
                return Ins(name, rd=vector, rs1=base, text=text)
            return Ins(name, rs1=base, rs2=vector, text=text)
    except (IndexError, ValueError) as error:
        raise LitmusError(f"malformed instruction: {text!r}") from error
    raise LitmusError(f"unknown instruction: {text!r}")


def _conjunction(text: str, addresses: dict[str, int]) -> list[tuple[str, int]]:
    """Return the equalities of a conjunction, or nothing for another condition."""
    match = re.fullmatch(r"\s*\(?([^()~\\]*(?:/\\[^()~\\]*)*)\)?\s*", text)
    equalities = []
    for atom in match[1].split("/\\") if match is not None else ():
        left, equals, right = (part.strip() for part in atom.partition("="))
        if not equals:
            raise LitmusError(f"malformed condition: {atom!r}")
        observed = left[1:-1] if left.startswith("[") else left
        equalities.append((canonical(observed), _value(right, addresses)))
    return equalities


def _value(text: str, addresses: dict[str, int]) -> int:
    text = text.strip().removeprefix("&")
    try:
        return addresses[text] if text in addresses else int(text, 0)
    except ValueError as error:
        raise LitmusError(f"not a value: {text!r}") from error


def parse(source: str) -> Program:
    """Parse a test from its litmus text."""
    match = re.match(
        r"\s*RISCV\s+(?P<name>\S+)[^{]*\{(?P<init>[^}]*)\}(?P<body>.*?)"
        r"\n\s*(?:locations\s*\[[^]]*\]\s*)?(?:filter\b(?P<filter>.*?)\n\s*)?"
        r"(?:forall|~?exists)\b(?P<condition>.*)$",
        re.sub(r"\(\*.*?\*\)", "", source, flags=re.S),
        flags=re.S,
    )
    if match is None:
        raise LitmusError("expected RISCV <name> {init} columns exists (condition)")
    rows = [row for row in match["body"].split(";") if row.strip()]
    header = [cell.strip() for cell in rows[0].split("|")]
    if [cell[1:] for cell in header] != [str(i) for i in range(len(header))]:
        raise LitmusError(f"columns must be P0, P1, ...: {rows[0].strip()!r}")
    devices = frozenset(i for i, cell in enumerate(header) if cell[0] == "D")

    statements = [part.strip() for part in match["init"].split(";") if part.strip()]
    sizes: dict[str, int] = {}
    contents: list[tuple[str, int, str]] = []
    pending: list[tuple[int, int, str]] = []
    for statement in statements:
        left, _, right = (part.strip() for part in statement.partition("="))
        owner = re.fullmatch(r"(?:u?int\w*\s*\*?\s*)?\b(\d+):(\w+)", left)
        if owner is not None:
            pending.append((int(owner[1]), register(owner[2]), right or "0"))
            continue
        cell = re.fullmatch(
            r"(?:(u?int\w*\s*\*?)\s*)?\b([a-zA-Z]\w*)(?:\+(\d+))?", left
        )
        if cell is None:
            raise LitmusError(f"malformed initial state: {statement!r}")
        size = 8 if cell[1] and ("64" in cell[1] or "*" in cell[1]) else 4
        sizes.setdefault(cell[2], size)
        contents.append((cell[2], int(cell[3] or 0), right or "0"))
    for right in [text for *_, text in (*contents, *pending)]:
        if re.fullmatch(r"&?[a-zA-Z]\w*", right):
            sizes.setdefault(right.removeprefix("&"), 4)
    addresses = {
        name: DATA_BASE + index * DATA_STRIDE for index, name in enumerate(sizes)
    }
    registers: tuple[dict[int, int], ...] = tuple({} for _ in header)
    for agent, number, right in pending:
        registers[agent][number] = _value(right, addresses)
    memory: dict[int, int] = {}
    for name, offset, right in contents:
        value = _value(right, addresses)
        for index in range(sizes[name]):
            memory[addresses[name] + offset + index] = value >> 8 * index & 0xFF

    agents: list[list[Ins]] = [[] for _ in header]
    labels: list[dict[str, int]] = [{} for _ in header]
    for row in rows[1:]:
        cells = row.split("|")
        if len(cells) != len(header):
            raise LitmusError(f"expected {len(header)} columns: {row.strip()!r}")
        for agent, text in enumerate(cells):
            text = text.strip()
            label = re.match(r"([A-Z]\w*):", text)
            if label is not None:
                labels[agent][label[1]] = len(agents[agent])
                text = text[label.end() :].strip()
            if text:
                agents[agent].append(parse_instruction(text))

    required = _conjunction(match["filter"], addresses) if match["filter"] else []
    return Program(
        name=match["name"],
        agents=tuple(tuple(agent) for agent in agents),
        devices=devices,
        labels=tuple(labels),
        registers=registers,
        memory=memory,
        locations={name: (addresses[name], size) for name, size in sizes.items()},
        condition=tuple(_conjunction(match["condition"], addresses)),
        required=tuple(required),
        source=source,
    )


def _r_type(opcode: int, funct3: int, funct7: int, rd: int, rs1: int, rs2: int) -> int:
    return funct7 << 25 | rs2 << 20 | rs1 << 15 | funct3 << 12 | rd << 7 | opcode


def _i_type(opcode: int, funct3: int, rd: int, rs1: int, imm: int) -> int:
    return (imm & 0xFFF) << 20 | rs1 << 15 | funct3 << 12 | rd << 7 | opcode


def encode(ins: Ins, distance: int = 0) -> int:
    """Return the machine word of an instruction.

    ``distance`` is a branch's byte offset to its target.  The implicit reads and
    ``ncread`` have no encoding of their own.

    >>> hex(encode(parse_instruction("lw x5,0(x6)")))
    '0x32283'
    """
    name, vector = ins.name, ins.rd % VECTOR_REGISTER
    if (ins.aq or ins.rl) and (name in LOADS or name in STORES):
        raise LitmusError(f"{ins.text} has no encoding")
    if name in LOADS:
        funct3 = {"lb": 0, "lh": 1, "lw": 2, "ld": 3, "lbu": 4, "lhu": 5, "lwu": 6}
        return _i_type(0x03, funct3[name], ins.rd, ins.rs1, ins.imm)
    if name in STORES:
        funct3 = {"sb": 0, "sh": 1, "sw": 2, "sd": 3}
        high, low = ins.imm >> 5 & 0x7F, ins.imm & 0x1F
        return _r_type(0x23, funct3[name], high, low, ins.rs1, ins.rs2)
    if name in REGISTER_OPS:
        funct7, function = REGISTER_OPS[name]
        return _r_type(0x33, function, funct7, ins.rd, ins.rs1, ins.rs2)
    if name in IMMEDIATE_OPS:
        return _i_type(0x13, IMMEDIATE_OPS[name], ins.rd, ins.rs1, ins.imm)
    if name in BRANCHES:
        high = (distance >> 12 & 1) << 6 | distance >> 5 & 0x3F
        low = distance & 0x1E | distance >> 11 & 1
        return _r_type(0x63, BRANCHES[name], high, low, ins.rs1, ins.rs2)
    if ins.is_amo or name.startswith(("lr.", "sc.")):
        base, _, width = name.partition(".")
        function = {"lr": 0x02, "sc": 0x03, **AMO_FUNCTIONS}[base]
        ordering = function << 2 | ins.aq << 1 | ins.rl
        funct3_width = 2 if width == "w" else 3
        return _r_type(0x2F, funct3_width, ordering, ins.rd, ins.rs1, ins.rs2)
    if name in CACHE_OPS:
        return _i_type(0x0F, 2, 0, ins.rs1, CACHE_OPS[name])
    if name == "fence":
        sets = [sum(8 >> "iorw".index(c) for c in s) for s in (ins.pred, ins.succ)]
        return _i_type(0x0F, 0, 0, 0, sets[0] << 4 | sets[1])
    if name == "fence.tso":
        return 0x8330000F
    if name == "fence.i":
        return 0x0000100F
    if name == "sfence.vma":
        return 0x12000073
    if name == "vsetivli":
        # vtype: ma, ta, e32, m1.
        return 0xC00 << 20 | 0xD0 << 20 | ins.imm << 15 | 7 << 12 | 0x57
    if name == "vmv.v.i":
        return (
            0x17 << 26 | 1 << 25 | (ins.imm & 0x1F) << 15 | 3 << 12 | vector << 7 | 0x57
        )
    if name in ("vle32.v", "vse32.v"):
        data = (ins.rd if name == "vle32.v" else ins.rs2) % VECTOR_REGISTER
        opcode = 0x07 if name == "vle32.v" else 0x27
        return 1 << 25 | ins.rs1 << 15 | 6 << 12 | data << 7 | opcode
    raise LitmusError(f"{name} has no encoding")
