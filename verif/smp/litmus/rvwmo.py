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

"""An axiomatic solver for RVWMO litmus tests.

RVWMO allows an execution when some total order of its memory operations, the
global memory order, contains preserved program order and satisfies the load value
and atomicity axioms.  The progress axiom holds for every finite execution.  The
solver builds those orders one operation at a time, from the start: an operation
joins the order once every operation that must precede it has joined, and a load
takes its value from the load value axiom at that moment.  Every order that can be
completed is an allowed execution, and no other outcome is allowed.

Memory operations follow the ISA manual.  An aligned load, store, AMO, LR or
successful SC is one operation.  An AMO is a load and a store at once.  The elements
of a vector access and the two halves of a ``cbo.zero`` block are separate
operations.  Three kinds of operation go beyond the RVWMO chapter:

* Clean, flush and invalidate act as stores in the ordering rules and in ``fence``,
  and also precede later loads of the same block (CMO chapter).
* An instruction fetch reads memory without looking at the hart's own pending
  stores.  Only ``fence.i`` orders it, after the hart's earlier loads and stores.  A
  fetch precedes its own instruction's accesses, so ``fence.i`` also orders the
  accesses before it before those after it (Zifencei chapter).
* A page-walk read behaves the same way under ``sfence.vma`` (privileged
  architecture).

``Machine`` describes hardware that leaves out some of the orderings.  Running a
test on such a machine yields the executions that RVWMO forbids.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from .program import (
    BLOCK_BYTES,
    BRANCHES,
    IMMEDIATE_OPS,
    LOADS,
    REGISTER_OPS,
    STORES,
    VECTOR_REGISTER,
    Ins,
    LitmusError,
    Program,
)

RULES = frozenset(range(1, 14))
HALF_BLOCK = BLOCK_BYTES // 2
MAX_ELEMENTS = 8
_MASK64 = (1 << 64) - 1

# (agent, step in its executed sequence, part of the instruction)
Op = tuple[int, int, int]


@dataclass(frozen=True)
class Machine:
    """The orderings that a machine enforces.  The default is RVWMO."""

    # Preserved-program-order rules, by their number in the ISA manual.  Rules 9,
    # 10, and 12 always hold here, because an operation needs its operands and a
    # load cannot forward a value before its store has one.
    rules: frozenset[int] = RULES
    # A load returns the hart's own newer stores before they are visible.
    forwarding: bool = True
    # No other agent's store falls between an LR's source and its SC.
    atomicity: bool = True
    # FENCE.I, SFENCE.VMA, and the CMO chapter's overlapping-address rule.
    fetch_fence: bool = True
    translation_fence: bool = True
    cache_block_order: bool = True
    # A device performs its accesses in order.
    device_order: bool = True


RVWMO = Machine()


@dataclass(frozen=True)
class Step:
    """One executed instruction and the memory steps that it depends on."""

    agent: int
    index: int
    position: int
    ins: Ins
    # The step that last wrote each source register, or None for its initial value.
    writers: dict[int, int | None]
    address: frozenset[int]
    data: frozenset[int]
    control: frozenset[int]
    # Whether an SC succeeds, and whether a branch is taken.
    success: bool = True
    taken: bool = False
    # The LR that an SC is paired with, and the elements of a vector access.
    paired: int | None = None
    elements: int = 1


@dataclass(frozen=True)
class Access:
    """A memory operation in a finished execution."""

    kind: str
    address: int
    size: int
    read: int | None = None
    written: int | None = None
    # The operation that wrote each granule the access read; None is the initial
    # value.  Empty for an access that reads nothing.
    writers: tuple[tuple[int, Op | None], ...] = ()


@dataclass(frozen=True)
class Execution:
    """One completed execution."""

    program: Program
    steps: tuple[tuple[Step, ...], ...]
    order: tuple[Op, ...]
    accesses: dict[Op, Access]
    # The value each step left in its destination register.
    results: dict[tuple[int, int], tuple[int, ...]]
    final: dict[str, int]

    def outcome(self, names: tuple[str, ...]) -> tuple[int, ...]:
        """Return the final values of the named registers and locations."""
        return tuple(self.final[name] for name in names)

    @property
    def relations(self) -> tuple[object, ...]:
        """Return the reads-from and coherence orders with the control choices.

        Cache-block operations count as stores to their block.
        """
        stores: dict[int, list[Op]] = {}
        for op in self.order:
            access = self.accesses[op]
            if access.kind in "WAC":
                for byte in range(access.address, access.address + access.size):
                    stores.setdefault(byte, []).append(op)
        return (
            tuple((op, self.accesses[op].writers) for op in sorted(self.order)),
            tuple((byte, tuple(ops)) for byte, ops in sorted(stores.items())),
            tuple((s.success, s.taken) for steps in self.steps for s in steps),
        )


def _kind(ins: Ins) -> str:
    if ins.is_amo:
        return "A"
    if ins.name in LOADS or ins.name in ("lr.w", "lr.d", "vle32.v"):
        return "R"
    if ins.name in STORES or ins.name in ("sc.w", "sc.d", "vse32.v", "cbo.zero"):
        return "W"
    if ins.name.startswith("cbo."):
        return "C"
    return {"ifetch": "I", "ptw": "T", "ncread": "N"}.get(ins.name, "")


def _amo(name: str, old: int, operand: int, size: int) -> int:
    bits = 8 * size
    mask = (1 << bits) - 1
    old, operand = old & mask, operand & mask

    def signed(value: int) -> int:
        return value - (value >> (bits - 1) << bits)

    match name.partition(".")[0]:
        case "amoswap":
            return operand
        case "amoadd":
            return (old + operand) & mask
        case "amoxor":
            return old ^ operand
        case "amoand":
            return old & operand
        case "amoor":
            return old | operand
        case "amomin":
            return min(old, operand, key=signed)
        case "amomax":
            return max(old, operand, key=signed)
        case "amominu":
            return min(old, operand)
        case "amomaxu":
            return max(old, operand)
    raise LitmusError(f"unknown AMO: {name}")


def _paths(program: Program, agent: int) -> list[tuple[Step, ...]]:
    """Return every sequence of instructions that an agent can execute."""
    instructions, labels = program.agents[agent], program.labels[agent]
    finished: list[tuple[Step, ...]] = []

    def dependencies(steps: list[Step], step: int | None) -> frozenset[int]:
        """Return the memory steps that a register written by a step carries."""
        if step is None:
            return frozenset()
        source = steps[step]
        if _kind(source.ins):
            return frozenset({step})
        found: set[int] = set()
        for writer in source.writers.values():
            found |= dependencies(steps, writer)
        return frozenset(found)

    def walk(
        position: int,
        steps: list[Step],
        written: dict[int, int],
        control: frozenset[int],
        elements: int,
    ) -> None:
        if position == len(instructions):
            finished.append(tuple(steps))
            return
        ins = instructions[position]
        index = len(steps)
        kind = _kind(ins)
        address = [ins.rs1] if kind else []
        data = [ins.rs2] if kind in ("W", "A") and ins.name != "cbo.zero" else []
        plain = [] if kind else [ins.rs1, ins.rs2]
        if ins.name in IMMEDIATE_OPS:
            plain = [ins.rs1]
        writers = {r: written.get(r) for r in (*address, *data, *plain) if r}
        step = Step(
            agent,
            index,
            position,
            ins,
            writers,
            address=frozenset().union(
                *(dependencies(steps, writers.get(r)) for r in address)
            ),
            data=frozenset().union(
                *(dependencies(steps, writers.get(r)) for r in data)
            ),
            control=control,
            elements=elements if ins.name in ("vle32.v", "vse32.v") else 1,
        )
        if ins.rd:
            written = {**written, ins.rd: index}
        if ins.name in BRANCHES:
            target = labels.get(ins.target)
            if target is None or target <= position:
                raise LitmusError(f"branches must go forward to a label: {ins.text}")
            depends = frozenset().union(
                *(dependencies(steps, writer) for writer in writers.values())
            )
            for taken, next_position in ((False, position + 1), (True, target)):
                walk(
                    next_position,
                    [*steps, replace(step, taken=taken)],
                    written,
                    control | depends,
                    elements,
                )
            return
        if ins.name.startswith("sc."):
            reserving = [s for s in steps if s.ins.name[:3] in ("lr.", "sc.")]
            if reserving and reserving[-1].ins.name.startswith("lr."):
                paired = replace(step, paired=reserving[-1].index)
                walk(position + 1, [*steps, paired], written, control, elements)
            step = replace(step, success=False)
        if ins.name == "vsetivli":
            elements = ins.imm
        walk(position + 1, [*steps, step], written, control, elements)

    walk(0, [], {}, frozenset(), 1)
    return finished


@dataclass
class _State:
    order: tuple[Op, ...] = ()
    placed: frozenset[Op] = frozenset()
    # Stores and cache-block operations on each granule, in global memory order.
    history: dict[int, tuple[Op, ...]] = field(default_factory=dict)
    # For an operation that reads: each granule with its writer and its value.
    reads: dict[Op, tuple[tuple[int, Op | None, int], ...]] = field(
        default_factory=dict
    )

    # The last invalidation of each granule before an LR took its value.
    reservations: dict[Op, tuple[tuple[int, Op], ...]] = field(default_factory=dict)

    @property
    def key(self) -> tuple[object, ...]:
        return (
            self.placed,
            tuple(sorted(self.history.items())),
            tuple(sorted(self.reads.items(), key=lambda item: item[0])),
            tuple(sorted(self.reservations.items())),
        )


class _Run:
    """The search over one choice of branch directions and SC results."""

    def __init__(
        self, program: Program, machine: Machine, steps: tuple[tuple[Step, ...], ...]
    ) -> None:
        self.program = program
        self.machine = machine
        self.steps = steps
        sizes = [s.ins.size for path in steps for s in path if s.ins.size]
        self.grain = min([4, *sizes])
        self.kinds: dict[Op, str] = {}
        for path in steps:
            for step in path:
                kind = _kind(step.ins)
                if not kind or not step.success:
                    continue
                parts = 2 if step.ins.name == "cbo.zero" else step.elements
                for part in range(parts):
                    self.kinds[step.agent, step.index, part] = kind
        # Operations of earlier and of later instructions, in program order.
        self.earlier = {
            op: [a for a in self.kinds if a[0] == op[0] and a[1] < op[1]]
            for op in self.kinds
        }
        self.later = {
            op: [b for b in self.kinds if b[0] == op[0] and b[1] > op[1]]
            for op in self.kinds
        }
        self.required = {
            op: frozenset(a for a in self.earlier[op] if self._ordered(a, op))
            for op in self.kinds
        }

    def _step(self, op: Op) -> Step:
        return self.steps[op[0]][op[1]]

    def _ordered(self, a: Op, b: Op) -> bool:
        """Whether an ordering that needs no addresses or values puts a before b."""
        machine, rules = self.machine, self.machine.rules
        first, second = self._step(a), self._step(b)
        kind_a, kind_b = self.kinds[a], self.kinds[b]
        if a[0] in self.program.devices:
            return machine.device_order
        # An operation needs its operands, whichever rules a machine leaves out.
        if a[1] in second.address or (a[1] in second.data and kind_b in "WA"):
            return True
        between = self.steps[a[0]][a[1] + 1 : b[1]]
        if kind_a in "IT":
            return False
        if kind_a in "RWA":
            names = {step.ins.name for step in between}
            if machine.fetch_fence and "fence.i" in names and kind_b in "IRWA":
                return True
            if machine.translation_fence and "sfence.vma" in names and kind_b == "T":
                return True
        if kind_b in "IT":
            return False
        acquires, releases = _annotations(first.ins), _annotations(second.ins)
        paired = _is_rcsc(first.ins) and _is_rcsc(second.ins)
        return (
            (4 in rules and any(_fence(s.ins, kind_a, kind_b) for s in between))
            or (5 in rules and acquires[0])
            or (6 in rules and releases[1])
            or (7 in rules and paired)
            or (8 in rules and second.paired == a[1])
            or (11 in rules and kind_b in "WAC" and a[1] in second.control)
            or (
                # An SC that fails performs no operation, so nothing depends on it.
                13 in rules
                and kind_b in "WAC"
                and any(a[1] in step.address and step.success for step in between)
            )
        )

    # -- Registers and addresses ---------------------------------------------

    def _register(self, state: _State, step: Step, number: int) -> int | None:
        """Return a source register's value, or None until its sources are known."""
        if not number:
            return 0
        writer = step.writers.get(number)
        if writer is None:
            return self.program.registers[step.agent].get(number, 0)
        result = self._result(state, self.steps[step.agent][writer])
        return None if result is None else result[0]

    def _result(self, state: _State, step: Step) -> tuple[int, ...] | None:
        """Return the value that a step leaves in its destination register."""
        ins = step.ins
        if ins.name.startswith("sc."):
            if step.success and (step.agent, step.index, 0) not in state.placed:
                return None
            return (int(not step.success),)
        if _kind(ins):
            values = []
            for part in range(step.elements):
                read = state.reads.get((step.agent, step.index, part))
                if read is None:
                    return None
                values.append(_join(read, self.grain, ins.size, ins.signed))
            return tuple(values)
        if ins.name == "vmv.v.i":
            return (ins.imm,) * MAX_ELEMENTS
        first = self._register(state, step, ins.rs1)
        second = ins.imm
        if ins.name in REGISTER_OPS:
            operand = self._register(state, step, ins.rs2)
            if operand is None:
                return None
            second = operand
        if first is None:
            return None
        match ins.name.removesuffix("i"):
            case "add":
                return ((first + second) & _MASK64,)
            case "sub":
                return ((first - second) & _MASK64,)
            case "sll":
                return (first << second & _MASK64,)
            case "xor":
                return ((first ^ second) & _MASK64,)
            case "or":
                return ((first | second) & _MASK64,)
            case "and":
                return ((first & second) & _MASK64,)
        raise LitmusError(f"{ins.name} has no result")

    def _span(self, state: _State, op: Op) -> tuple[int, int] | None:
        """Return an operation's address and size, or None while unresolved."""
        step = self._step(op)
        base = self._register(state, step, step.ins.rs1)
        if base is None:
            return None
        address = base + step.ins.imm
        if self.kinds[op] == "C" or step.ins.name == "cbo.zero":
            address &= -BLOCK_BYTES
            size = BLOCK_BYTES if self.kinds[op] == "C" else HALF_BLOCK
            return address + op[2] * size, size
        size = step.ins.size
        if address % size:
            raise LitmusError(f"misaligned access: {step.ins.text}")
        return address + op[2] * size, size

    def _covers(self, state: _State, op: Op, granule: int) -> bool:
        span = self._span(state, op)
        return span is not None and span[0] <= granule < span[0] + span[1]

    def _stored(self, state: _State, op: Op) -> int | None:
        """Return the value that a store or AMO writes, or None while unresolved."""
        step = self._step(op)
        ins = step.ins
        if ins.name == "cbo.zero":
            return 0
        if ins.name == "vse32.v":
            writer = step.writers.get(ins.rs2)
            source = None if writer is None else self.steps[op[0]][writer]
            elements = None if source is None else self._result(state, source)
            return None if elements is None else elements[op[2]] & 0xFFFF_FFFF
        operand = self._register(state, step, ins.rs2)
        if operand is None:
            return None
        if ins.is_amo:
            read = state.reads.get(op)
            if read is None:
                return None
            old = _join(read, self.grain, ins.size, signed=False)
            return _amo(ins.name, old, operand, ins.size)
        return operand & ((1 << 8 * ins.size) - 1)

    def _initial(self, granule: int) -> int:
        memory = self.program.memory
        return sum(memory.get(granule + i, 0) << 8 * i for i in range(self.grain))

    def _written(self, state: _State, op: Op | None, granule: int) -> int | None:
        """Return the value that an operation wrote to one granule."""
        if op is None:
            return self._initial(granule)
        span, value = self._span(state, op), self._stored(state, op)
        if span is None or value is None:
            return None
        return value >> 8 * (granule - span[0]) & ((1 << 8 * self.grain) - 1)

    # -- Placing one operation -----------------------------------------------

    def _sources(self, state: _State, op: Op, granule: int) -> list[Op | None] | None:
        """Return the possible writers of a granule that op reads next.

        This is the load value axiom.  A pending store that is earlier in program
        order will be later in the global order than every store placed so far, so
        the youngest of those wins.  None means that op cannot be placed yet.
        """
        machine, kind = self.machine, self.kinds[op]
        history = state.history.get(granule, ())
        stores = [a for a in history if self.kinds[a] != "C"]
        if kind in "RA":
            pending = [
                a
                for a in self.earlier[op]
                if a not in state.placed and self._covers(state, a, granule)
            ]
            if machine.cache_block_order and any(self.kinds[a] == "C" for a in pending):
                return None
            own = [a for a in pending if self.kinds[a] in "WA"]
            if own and machine.forwarding:
                source = own[-1]
                # Rule 3 holds a load back from a pending AMO or SC.  An AMO has no
                # value to forward before it joins the order anyway.
                conditional = self._step(source).paired is not None
                if self.kinds[source] == "A" or (conditional and 3 in machine.rules):
                    return None
                return None if self._stored(state, source) is None else [source]
        if kind not in "NRA":
            return [stores[-1] if stores else None]
        # Track the possible sources in backing memory (mem) and the coherent
        # cache view (coh).  A store updates coh and may silently write back to
        # mem; cbo.clean/cbo.flush writes coh back to mem without resurrecting a
        # value discarded by an earlier cbo.inval; cbo.inval drops dirty cache
        # state so coh falls back to mem.
        mem: list[Op | None] = [None]
        coh: list[Op | None] = [None]
        for a in history:
            if self._is_store(a):
                coh = [a]
                mem = [*mem, a]
            else:
                name = self._step(a).ins.name
                if name in ("cbo.clean", "cbo.flush"):
                    mem = list(coh)
                elif name == "cbo.inval":
                    coh = list(mem)
        return mem if kind == "N" else coh

    def _is_store(self, op: Op) -> bool:
        return self.kinds[op] in "WA"

    def _place(self, state: _State, op: Op) -> Iterator[_State]:
        """Yield each state in which op is the next operation in the global order."""
        rules = self.machine.rules
        kind, step = self.kinds[op], self._step(op)
        span = self._span(state, op)
        if span is None:
            return
        granules = range(span[0], span[0] + span[1], self.grain)
        later = [b for b in self.later[op] if b in state.placed]
        if kind in "WAC" and 1 in rules:
            for a in self.earlier[op]:
                if a not in state.placed and self.kinds[a] in "RWAC":
                    if any(self._covers(state, a, g) for g in granules):
                        return
            for b in later:
                if self.kinds[b] in "WAC" and any(
                    self._covers(state, b, g) for g in granules
                ):
                    return
        if step.paired is not None and not self._atomic(state, op):
            return

        choices: list[list[tuple[int, Op | None, int]]] = []
        if kind not in "WC":
            for granule in granules:
                sources = self._sources(state, op, granule)
                if sources is None:
                    return
                options = []
                for source in sources:
                    value = self._written(state, source, granule)
                    if value is None:
                        return
                    options.append((granule, source, value))
                choices.append(options)
        reservations = state.reservations
        if step.ins.name.startswith("lr."):
            invalidations = []
            for granule in granules:
                for entry in reversed(state.history.get(granule, ())):
                    if self._step(entry).ins.name == "cbo.inval":
                        invalidations.append((granule, entry))
                        break
            if invalidations:
                reservations = {**reservations, op: tuple(invalidations)}
        for read in itertools.product(*choices):
            result = _State(
                (*state.order, op),
                state.placed | {op},
                dict(state.history),
                dict(state.reads),
                reservations,
            )
            if kind not in "WC":
                result.reads[op] = tuple(read)
            if kind in "WAC":
                for granule in granules:
                    result.history[granule] = (*result.history.get(granule, ()), op)
            if self._consistent(result, op, later) and self._branches(result, op[0]):
                yield result

    def _atomic(self, state: _State, op: Op) -> bool:
        """Whether an SC placed now satisfies the atomicity axiom."""
        step = self._step(op)
        reserve = (op[0], step.paired or 0, 0)
        span, held = self._span(state, op), self._span(state, reserve)
        # A reservation set covers at most one cache block (Za64rs).
        if (
            span is None
            or held is None
            or span[0] // BLOCK_BYTES != held[0] // BLOCK_BYTES
        ):
            return False
        if not self.machine.atomicity:
            return True
        invalidations = dict(state.reservations.get(reserve, ()))
        for granule, source, _ in state.reads.get(reserve, ()):
            history = state.history.get(granule, ())
            if source is not None and source not in history:
                return False
            # A pre-LR invalidation can restore an older backing-memory
            # value. It cannot move the reservation past a later store.
            invalidation = invalidations.get(granule)
            floor = max(
                (
                    history.index(entry)
                    for entry in (source, invalidation)
                    if entry is not None
                ),
                default=-1,
            )
            if any(self._is_store(a) and a[0] != op[0] for a in history[floor + 1 :]):
                return False
        return True

    def _consistent(self, state: _State, op: Op, later: list[Op]) -> bool:
        """Whether later instructions that went first may keep their results."""
        machine, kind = self.machine, self.kinds[op]
        if 1 in machine.rules and kind in "RWAC":
            # A later store to the same bytes cannot go first.  Placing it could
            # not rule that out before this operation's address was known.
            span = self._span(state, op)
            assert span is not None
            granules = range(span[0], span[0] + span[1], self.grain)
            if any(
                self.kinds[b] in "WAC"
                and any(self._covers(state, b, g) for g in granules)
                for b in later
            ):
                return False
        for b in later:
            if b not in state.reads or self.kinds[b] not in "RA":
                continue
            for granule, source, _ in state.reads[b]:
                if not self._covers(state, op, granule):
                    continue
                if kind == "C" and machine.cache_block_order:
                    return False
                if kind in "WA" and machine.forwarding:
                    # op is later in the global order than anything b could see, so
                    # b had to read from op or from a store that is still pending.
                    if source != op and (source is None or source in state.placed):
                        return False
                if kind in "RA" and 2 in machine.rules:
                    between = any(
                        self._is_store(a) and self._covers(state, a, granule)
                        for a in self.earlier[b]
                        if a[1] > op[1]
                    )
                    own = {g: w for g, w, _ in state.reads[op]}
                    if not between and own[granule] != source:
                        return False
        return True

    def _branches(self, state: _State, agent: int) -> bool:
        """Whether every resolved branch goes the way that this run assumes."""
        for step in self.steps[agent]:
            if step.ins.name in BRANCHES:
                first = self._register(state, step, step.ins.rs1)
                second = self._register(state, step, step.ins.rs2)
                if first is None or second is None:
                    continue
                if ((first == second) == (step.ins.name == "beq")) != step.taken:
                    return False
        return True

    # -- The search ----------------------------------------------------------

    def explore(self) -> Iterator[Execution]:
        """Yield each distinct completed execution of this run."""
        start = _State()
        if not all(self._branches(start, agent) for agent in range(len(self.steps))):
            return
        stack, seen = [start], {start.key}
        while stack:
            state = stack.pop()
            if len(state.placed) == len(self.kinds):
                yield self._finish(state)
                continue
            for op, required in self.required.items():
                if op in state.placed or not required <= state.placed:
                    continue
                for following in self._place(state, op):
                    key = following.key
                    if key not in seen:
                        seen.add(key)
                        stack.append(following)

    def _finish(self, state: _State) -> Execution:
        accesses = {}
        for op in state.order:
            span = self._span(state, op)
            assert span is not None
            kind, read = self.kinds[op], state.reads.get(op)
            accesses[op] = Access(
                kind,
                *span,
                None if read is None else _join(read, self.grain, span[1], False),
                self._stored(state, op) if kind in "WA" else None,
                tuple((granule, source) for granule, source, _ in read or ()),
            )
        results: dict[tuple[int, int], tuple[int, ...]] = {}
        final: dict[str, int] = {}
        for agent, path in enumerate(self.steps):
            registers: dict[int, tuple[int, ...]] = {
                number: (value,)
                for number, value in self.program.registers[agent].items()
            }
            for step in path:
                if step.ins.rd:
                    result = self._result(state, step)
                    assert result is not None
                    results[agent, step.index] = registers[step.ins.rd] = result
            for number in range(1, 32):
                final[f"{agent}:x{number}"] = registers.get(number, (0,))[0]
                vector = registers.get(VECTOR_REGISTER + number, ())
                for element, value in enumerate(vector):
                    final[f"{agent}:v{number}[{element}]"] = value
        for name, (address, size) in self.program.locations.items():
            final[name] = 0
            for offset in range(0, size, self.grain):
                history = state.history.get(address + offset, ())
                stores = [a for a in history if self._is_store(a)]
                source = stores[-1] if stores else None
                part = self._written(state, source, address + offset)
                assert part is not None
                final[name] |= part << 8 * offset
        return Execution(
            self.program, self.steps, state.order, accesses, results, final
        )


def _join(
    read: tuple[tuple[int, Op | None, int], ...], grain: int, size: int, signed: bool
) -> int:
    value = sum(part << 8 * grain * i for i, (_, _, part) in enumerate(read))
    if signed and value >> (8 * size - 1):
        value |= _MASK64 & -(1 << 8 * size)
    return value


def _annotations(ins: Ins) -> tuple[bool, bool]:
    """Return whether an instruction has an acquire and a release annotation.

    An LR with only ``rl`` set and an SC with only ``aq`` set have none.
    """
    both = ins.aq and ins.rl
    return (
        both or (ins.aq and not ins.name.startswith("sc.")),
        both or (ins.rl and not ins.name.startswith("lr.")),
    )


def _is_rcsc(ins: Ins) -> bool:
    """Whether an instruction has an RCsc annotation.

    Every annotation of an AMO, LR or SC is RCsc.  The ISA has no load-acquire or
    store-release.  litmus-tests-riscv uses them, as RCpc unless both bits are set.
    """
    if ins.name in LOADS or ins.name in STORES:
        return ins.aq and ins.rl
    return any(_annotations(ins))


def _fence(ins: Ins, first: str, second: str) -> bool:
    """Whether a fence orders an operation of one kind before one of another."""
    loads, stores = "RA", "WAC"
    if ins.name == "fence.tso":
        return (first in loads and second in "RWAC") or (
            first in stores and second in stores
        )
    if ins.name != "fence":
        return False
    before = (first in loads and "r" in ins.pred) or (
        first in stores and "w" in ins.pred
    )
    after = (second in loads and "r" in ins.succ) or (
        second in stores and "w" in ins.succ
    )
    return before and after


def executions(program: Program, machine: Machine = RVWMO) -> Iterator[Execution]:
    """Yield every execution of a test that the machine allows."""
    paths = [_paths(program, agent) for agent in range(len(program.agents))]
    for steps in itertools.product(*paths):
        yield from _Run(program, machine, steps).explore()


def outcomes(
    program: Program, names: tuple[str, ...], machine: Machine = RVWMO
) -> dict[tuple[int, ...], Execution]:
    """Return each allowed outcome of the named values with one execution of it."""
    found: dict[tuple[int, ...], Execution] = {}
    for execution in executions(program, machine):
        found.setdefault(execution.outcome(names), execution)
    return found
