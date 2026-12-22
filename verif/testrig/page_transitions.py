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

"""Directed Sv39 page-transition traces for TestRIG (FROST vs Sail).

Each case changes a translation that both implementations have already used
and reads the result back through every address-space tag that shares it:

  shared_tags
    One page-table root under ASIDs 0x001 and 0x101. A non-global leaf goes
    A -> B -> A for each operand form of sfence.vma and again for each form of
    sinval.vma inside one sfence.w.inval / sfence.inval.ir bracket. Both tags
    read every mapping, and a store through each tag is read through the other
    tag and through the physical address.
  execute_retry
    A readable leaf loses X and regains it. Fetches at 0x00605020 fault under
    both tags, and sret retries the second one at the same PC.
  gigapage_read_only
    A store through a read-only 1 GiB leaf faults without changing memory. A
    permitted store through a second root is then visible through that leaf.
    A 1 GiB leaf with a misaligned PPN faults on a load.
  split_store
    An sd whose upper page refuses the store, for all seven page splits, then
    a repair and a retry at the same PC. The 3+5 split meets an invalid, a
    read-only and a D-clear upper leaf, and the others one of the three each.

Every change to a PTE is followed by a covering fence before the next access
that could use it, so both implementations must return the new translation.

The builder records the PC, next PC, privilege and trap of every instruction
from the program it lays out. page_transitions_oracle.py holds the expected values.
"""

from dataclasses import dataclass
from pathlib import Path

from testrig.mmu import (
    MRET,
    MSTATUS_MPP_S,
    PRIV_M,
    PRIV_S,
    PTE_A,
    PTE_D,
    PTE_R,
    PTE_V,
    PTE_W,
    PTE_X,
    SRET,
    Instruction,
    alu_imm,
    csrr,
    csrw,
    jalr,
    load,
    load_u64,
    make_pte,
    make_satp,
    sfence_vma,
    store,
)
from testrig.svinval import SFENCE_INVAL_IR, SFENCE_W_INVAL, sinval_vma

# Code addresses. The harness injects words by position, so these only have to
# be mapped; each block starts at its own address to keep PCs distinct.
ENTRY_PC = 0x8000_0000
MACHINE_TRAP_PC = 0x8004_0000
SUPERVISOR_TRAP_PC = 0x8008_0000
SUPERVISOR_PC = 0x8001_0000
RETURN_PC = 0x8001_1000
RESUME_PC = 0x8001_2000

# Page tables, all inside the identity gigapage.
ROOT_A = 0x8010_0000
ROOT_B = 0x8010_1000
L1_TABLE = 0x8010_2000
L0_TABLE = 0x8010_3000

ASID_LOW = 0x001
ASID_HIGH = 0x101
ASID_OTHER_ROOT = 0x102
# Bits above ASIDLEN = 9 in an sfence.vma or sinval.vma operand are ignored.
ASID_IGNORED_BITS = 0x5A << 9

READ = PTE_V | PTE_R | PTE_A | PTE_D
READ_WRITE = READ | PTE_W
READ_EXECUTE = READ | PTE_X
IDENTITY = READ_WRITE | PTE_X

SHARED_VA = 0x0020_C020
SHARED_FRAME_A = 0x8040_0000
SHARED_FRAME_B = 0x80A0_0000

EXECUTE_VA = 0x0060_5020
EXECUTE_FRAME = 0x80B0_5000

GIGAPAGE_VA = 0xC030_0020
GIGAPAGE_WORD = 0x8030_0020
MISALIGNED_GIGAPAGE_VA = 0x1_8030_0020

SPLIT_UPPER_VA = 0x0040_1000
SPLIT_LOWER_FRAME = 0x8040_0000
SPLIT_UPPER_FRAME = 0x80A0_3000
# The first round is the 3+5 split at 0x00400ffd.
SPLIT_ROUNDS = (
    (3, "invalid"),
    (1, "read_only"),
    (2, "clean"),
    (4, "invalid"),
    (5, "read_only"),
    (6, "clean"),
    (7, "invalid"),
    (3, "read_only"),
    (3, "clean"),
)
SPLIT_REFUSALS = {
    "invalid": READ_WRITE & ~PTE_V,
    "read_only": READ,
    "clean": READ_WRITE & ~PTE_D,
}

# Fence families and the four (rs1, rs2) operand forms, in replay order.
FENCE_FAMILIES = ("sfence", "sinval")
FENCE_FORMS = ("all", "va", "asid", "va_asid")

# Fixed registers. x5..x7 build constants; x20 receives observed values.
OBSERVED = 20


@dataclass(frozen=True)
class Step:
    """One injected word with the control flow the program expects of it."""

    instruction: Instruction
    pc: int
    next_pc: int
    mode: int
    trap: bool = False
    # Names a register value that page_transitions_oracle.py checks on both sides.
    label: str = ""
    # A fetch fault may be reported without the instruction bits.
    fetch_fault: bool = False
    # Bytes on the lower page of a store that faults on its upper page.
    split_bytes: int = 0


@dataclass(frozen=True)
class Case:
    """One replay input and the steps it must take."""

    name: str
    steps: tuple[Step, ...]

    @property
    def words(self) -> list[int]:
        """Return the injected instruction words."""
        return [step.instruction.word for step in self.steps]

    def index(self, label: str) -> int:
        """Return the position of a labelled step."""
        return next(i for i, step in enumerate(self.steps) if step.label == label)

    def render(self) -> str:
        """Format the case as an engine trace file."""
        lines = [f"# Sv39 page transition: {self.name}", ".noshrink"]
        lines += [
            f".4byte {step.instruction.word:#010x} # {step.instruction.text}"
            + (f" ({step.label})" if step.label else "")
            + (" (traps)" if step.trap else "")
            for step in self.steps
        ]
        return "\n".join(lines) + "\n"


class _Program:
    """Lay out one case and follow its PC and privilege."""

    def __init__(self, name: str, identity: int) -> None:
        """Start at the reset PC with a no-op that identifies the stream."""
        self.name = name
        self.steps: list[Step] = []
        self.pc = ENTRY_PC
        self.mode = PRIV_M
        self.emit(alu_imm("addi", 0, 0, identity))

    def emit(
        self,
        instruction: Instruction,
        *,
        to: int | None = None,
        mode: int | None = None,
        label: str = "",
    ) -> None:
        """Append a word that retires; `to` is the target of a taken jump."""
        target = self.pc + 4 if to is None else to
        self.steps.append(Step(instruction, self.pc, target, self.mode, label=label))
        self.pc = target
        self.mode = self.mode if mode is None else mode

    def fault(
        self,
        instruction: Instruction,
        *,
        fetch_fault: bool = False,
        split_bytes: int = 0,
    ) -> int:
        """Append a word that traps to the S-mode handler and return its PC."""
        pc = self.pc
        self.steps.append(
            Step(
                instruction,
                pc,
                SUPERVISOR_TRAP_PC,
                self.mode,
                trap=True,
                fetch_fault=fetch_fault,
                split_bytes=split_bytes,
            )
        )
        self.pc, self.mode = SUPERVISOR_TRAP_PC, PRIV_S
        return pc

    def li(self, rd: int, value: int) -> None:
        """Load a constant."""
        for instruction in load_u64(rd, value):
            self.emit(instruction)

    def write(self, address: int, value: int) -> None:
        """Store a doubleword at a physical or identity-mapped address."""
        self.li(5, address)
        self.li(6, value)
        self.emit(store("sd", 6, 5, 0))

    def pte(self, table: int, index: int, physical: int, flags: int) -> None:
        """Write one page-table entry during setup."""
        self.write(table + 8 * index, make_pte(physical, flags))

    def read(self, label: str, base: int, offset: int = 0) -> None:
        """Load a doubleword whose value is checked."""
        self.emit(load("ld", OBSERVED, base, offset), label=label)

    def read_trap(self, label: str) -> None:
        """Read the trap CSRs and the saved privilege in the S-mode handler."""
        for name in ("scause", "sepc", "stval", "sstatus"):
            self.emit(csrr(OBSERVED, name), label=f"{label}/{name}")

    def setup(self, *roots: int) -> None:
        """Set the trap vectors, delegation and an identity gigapage per root."""
        self.li(5, MACHINE_TRAP_PC)
        self.emit(csrw("mtvec", 5))
        self.li(5, SUPERVISOR_TRAP_PC)
        self.emit(csrw("stvec", 5))
        self.li(5, (1 << 12) | (1 << 13) | (1 << 15))
        self.emit(csrw("medeleg", 5))
        for root in roots:
            self.pte(root, 2, 0x8000_0000, IDENTITY)

    def enter_supervisor(self, satp_register: int) -> None:
        """Order the tables and return to S-mode under the given satp."""
        self.emit(csrw("satp", satp_register))
        self.emit(sfence_vma(0, 0))
        self.li(5, MSTATUS_MPP_S)
        self.emit(csrw("mstatus", 5))
        self.li(5, SUPERVISOR_PC)
        self.emit(csrw("mepc", 5))
        self.emit(MRET, to=SUPERVISOR_PC, mode=PRIV_S)

    def resume_at(self, pc: int) -> None:
        """Leave the S-mode handler for a chosen address."""
        self.li(5, pc)
        self.emit(csrw("sepc", 5))
        self.emit(SRET, to=pc)

    def fence(
        self, family: str, form: str, va: int, asids: tuple[int, ...] = ()
    ) -> None:
        """Order a PTE change with one operand form.

        `va` and `asids` are registers. A form that names an ASID is issued for
        every tag that uses the leaf. The sinval forms share one bracket.
        """
        rs1 = va if form in ("va", "va_asid") else 0
        operands = asids if form in ("asid", "va_asid") else (0,)
        if family == "sfence":
            for rs2 in operands:
                self.emit(sfence_vma(rs1, rs2))
            return
        self.emit(Instruction(SFENCE_W_INVAL, "sfence.w.inval"))
        for rs2 in operands:
            self.emit(Instruction(sinval_vma(rs1, rs2), f"sinval.vma x{rs1}, x{rs2}"))
        self.emit(Instruction(SFENCE_INVAL_IR, "sfence.inval.ir"))

    def finish(self) -> Case:
        """Return the completed case."""
        return Case(self.name, tuple(self.steps))


def _shared_tags(identity: int) -> Case:
    """Remap one leaf A -> B -> A and observe it under both tags."""
    p = _Program("shared_tags", identity)
    p.setup(ROOT_A)
    p.pte(ROOT_A, 0, L1_TABLE, PTE_V)
    p.pte(L1_TABLE, 1, L0_TABLE, PTE_V)
    p.pte(L0_TABLE, 12, SHARED_FRAME_A, READ_WRITE)
    for address, value in (
        (SHARED_FRAME_A + 0x20, 0x11A1),
        (SHARED_FRAME_A + 0x28, 0x3A3A),
        (SHARED_FRAME_B + 0x20, 0x22B2),
        (SHARED_FRAME_B + 0x28, 0x3B3B),
    ):
        p.write(address, value)
    low, high, va, slot, leaf_a, leaf_b, asid_low, asid_high, frame_a, frame_b = range(
        8, 18
    )
    for register, value in (
        (low, make_satp(ASID_LOW, ROOT_A)),
        (high, make_satp(ASID_HIGH, ROOT_A)),
        (va, SHARED_VA),
        (slot, L0_TABLE + 8 * 12),
        (leaf_a, make_pte(SHARED_FRAME_A, READ_WRITE)),
        (leaf_b, make_pte(SHARED_FRAME_B, READ_WRITE)),
        (asid_low, ASID_LOW),
        (asid_high, ASID_HIGH | ASID_IGNORED_BITS),
        (frame_a, SHARED_FRAME_A + 0x20),
        (frame_b, SHARED_FRAME_B + 0x20),
    ):
        p.li(register, value)
    p.enter_supervisor(low)
    asids = (asid_low, asid_high)
    number = 0
    for family in FENCE_FAMILIES:
        for form in FENCE_FORMS:
            name = f"{family}/{form}"
            p.emit(csrw("satp", low))
            p.read(f"{name}/warm/001", va)
            p.emit(csrw("satp", high))
            p.read(f"{name}/warm/101", va)
            p.emit(store("sd", leaf_b, slot, 0))
            p.fence(family, form, va, asids)
            p.read(f"{name}/b/101", va)
            p.emit(csrw("satp", low))
            p.read(f"{name}/b/001", va)
            p.li(21, 0x5000 + number)
            p.emit(store("sd", 21, va, 8))
            p.emit(csrw("satp", high))
            p.read(f"{name}/stored_b/101", va, 8)
            p.read(f"{name}/stored_b/frame", frame_b, 8)
            p.read(f"{name}/kept_a/frame", frame_a, 8)
            p.emit(store("sd", leaf_a, slot, 0))
            p.fence(family, form, va, asids)
            p.read(f"{name}/a/101", va)
            p.emit(csrw("satp", low))
            p.read(f"{name}/a/001", va)
            p.read(f"{name}/kept_a/001", va, 8)
            p.emit(csrw("satp", high))
            p.li(21, 0x6000 + number)
            p.emit(store("sd", 21, va, 8))
            p.emit(csrw("satp", low))
            p.read(f"{name}/stored_a/001", va, 8)
            p.read(f"{name}/stored_a/frame", frame_a, 8)
            p.read(f"{name}/kept_b/frame", frame_b, 8)
            number += 1
    return p.finish()


def _execute_retry(identity: int) -> Case:
    """Remove X from a readable leaf, fault under both tags, restore and retry."""
    p = _Program("execute_retry", identity)
    p.setup(ROOT_A)
    p.pte(ROOT_A, 0, L1_TABLE, PTE_V)
    p.pte(L1_TABLE, 3, L0_TABLE, PTE_V)
    p.pte(L0_TABLE, 5, EXECUTE_FRAME, READ_EXECUTE)
    p.write(EXECUTE_FRAME + 0x20, 0x33C3)
    low, high, va, slot, leaf_x, leaf_nx, asid_low, asid_high, back, frame = range(
        8, 18
    )
    for register, value in (
        (low, make_satp(ASID_LOW, ROOT_A)),
        (high, make_satp(ASID_HIGH, ROOT_A)),
        (va, EXECUTE_VA),
        (slot, L0_TABLE + 8 * 5),
        (leaf_x, make_pte(EXECUTE_FRAME, READ_EXECUTE)),
        (leaf_nx, make_pte(EXECUTE_FRAME, READ)),
        (asid_low, ASID_LOW),
        (asid_high, ASID_HIGH),
        (back, RETURN_PC),
        (frame, EXECUTE_FRAME + 0x20),
    ):
        p.li(register, value)
    asids = (asid_low, asid_high)

    def execute(marker: int, label: str) -> None:
        p.emit(jalr(1, va, 0), to=EXECUTE_VA)
        p.emit(alu_imm("addi", OBSERVED, 0, marker), label=label)
        p.emit(jalr(0, back, 0), to=RETURN_PC)

    def refused(marker: int, label: str) -> None:
        p.emit(jalr(1, va, 0), to=EXECUTE_VA)
        p.fault(alu_imm("addi", OBSERVED, 0, marker), fetch_fault=True)
        p.read_trap(label)
        p.read(f"{label}/readable", va)

    p.enter_supervisor(low)
    execute(0x101, "before/001")
    p.emit(csrw("satp", high))
    execute(0x102, "before/101")
    p.emit(store("sd", leaf_nx, slot, 0))
    p.fence("sfence", "va_asid", va, asids)
    # The first fault moves on to the other tag; the second one is retried.
    refused(0x201, "refused/101")
    p.resume_at(RESUME_PC)
    p.emit(csrw("satp", low))
    refused(0x202, "refused/001")
    p.emit(store("sd", leaf_x, slot, 0))
    p.fence("sfence", "va_asid", va, asids)
    p.emit(SRET, to=EXECUTE_VA)
    p.emit(alu_imm("addi", OBSERVED, 0, 0x301), label="retried/001")
    p.emit(jalr(0, back, 0), to=RETURN_PC)
    p.emit(csrw("satp", high))
    execute(0x302, "after/101")
    p.read("data/101", va)
    p.emit(csrw("satp", low))
    p.read("data/001", va)
    p.read("data/frame", frame)
    return p.finish()


def _gigapage_read_only(identity: int) -> Case:
    """Refuse a store through a read-only 1 GiB leaf and allow one beside it."""
    p = _Program("gigapage_read_only", identity)
    p.setup(ROOT_A, ROOT_B)
    p.pte(ROOT_A, 3, 0x8000_0000, READ_WRITE)
    p.pte(ROOT_B, 3, 0x8000_0000, READ)
    # A level-2 leaf needs 18 clear low PPN bits; 0x80200000 leaves one set.
    p.pte(ROOT_B, 6, 0x8020_0000, READ_WRITE)
    p.write(GIGAPAGE_WORD - 8, 0x4C4C)
    p.write(GIGAPAGE_WORD, 0x4040)
    p.write(GIGAPAGE_WORD + 8, 0x4D4D)
    writable, read_only, va, word, slot, misaligned = range(8, 14)
    for register, value in (
        (writable, make_satp(ASID_LOW, ROOT_A)),
        (read_only, make_satp(ASID_OTHER_ROOT, ROOT_B)),
        (va, GIGAPAGE_VA),
        (word, GIGAPAGE_WORD),
        (slot, ROOT_B + 8 * 3),
        (misaligned, MISALIGNED_GIGAPAGE_VA),
        (21, 0x3141_5926),
        (22, 0x5A5A_1234),
        (23, 0x2718_2818),
    ):
        p.li(register, value)

    def frame(label: str) -> None:
        p.read(f"{label}/word", word)
        p.read(f"{label}/below", word, -8)
        p.read(f"{label}/above", word, 8)

    p.enter_supervisor(writable)
    p.emit(store("sd", 21, va, 0))
    p.read("first/writable", va)
    p.emit(csrw("satp", read_only))
    p.read("first/read_only", va)
    p.fault(store("sd", 22, va, 0))
    p.read_trap("refused")
    p.read("refused/leaf", slot)
    frame("refused")
    p.resume_at(RESUME_PC)
    p.read("kept/read_only", va)
    p.fault(load("ld", OBSERVED, misaligned, 0))
    p.read_trap("misaligned")
    p.resume_at(RETURN_PC)
    p.emit(csrw("satp", writable))
    p.emit(store("sd", 23, va, 0))
    p.emit(csrw("satp", read_only))
    p.read("second/read_only", va)
    frame("second")
    return p.finish()


def _split_store(identity: int) -> Case:
    """Fault a store on its upper page, compare both frames, repair and retry."""
    p = _Program("split_store", identity)
    p.setup(ROOT_A)
    p.pte(ROOT_A, 0, L1_TABLE, PTE_V)
    p.pte(L1_TABLE, 2, L0_TABLE, PTE_V)
    p.pte(L0_TABLE, 0, SPLIT_LOWER_FRAME, READ_WRITE)
    p.pte(L0_TABLE, 1, SPLIT_UPPER_FRAME, READ_WRITE)
    p.write(SPLIT_LOWER_FRAME + 0xFF0, 0x3F3E_3D3C_3B3A_3938)
    p.write(SPLIT_UPPER_FRAME + 8, 0x8F8E_8D8C_8B8A_8988)
    satp, va, slot, lower, upper, data, older, old_lower, old_upper, leaf, upper_va = (
        range(8, 19)
    )
    for register, value in (
        (satp, make_satp(ASID_LOW, ROOT_A)),
        (va, SPLIT_UPPER_VA - 8),
        (slot, L0_TABLE + 8),
        (lower, SPLIT_LOWER_FRAME + 0xFF8),
        (upper, SPLIT_UPPER_FRAME),
        (data, 0x1716_1514_1312_1110),
        (older, 0x5E),
        (old_lower, 0x4746_4544_4342_4140),
        (old_upper, 0x8786_8584_8382_8180),
        (leaf, make_pte(SPLIT_UPPER_FRAME, READ_WRITE)),
        (upper_va, SPLIT_UPPER_VA),
    ):
        p.li(register, value)

    def frames(label: str) -> None:
        p.read(f"{label}/lower", lower)
        p.read(f"{label}/upper", upper)
        p.read(f"{label}/below", lower, -8)
        p.read(f"{label}/above", upper, 8)

    p.enter_supervisor(satp)
    for low, refusal in SPLIT_ROUNDS:
        name = f"{low}+{8 - low}/{refusal}"
        split = store("sd", data, va, 8 - low)
        p.emit(store("sd", old_lower, lower, 0))
        p.emit(store("sd", old_upper, upper, 0))
        p.li(21, make_pte(SPLIT_UPPER_FRAME, SPLIT_REFUSALS[refusal]))
        p.emit(store("sd", 21, slot, 0))
        p.fence("sfence", "va", upper_va)
        # No fence separates the older byte store from the split store.
        p.emit(store("sb", older, va, 0))
        pc = p.fault(split, split_bytes=low)
        p.read_trap(f"{name}/refused")
        p.read(f"{name}/refused/leaf", slot)
        frames(f"{name}/refused")
        p.emit(store("sd", leaf, slot, 0))
        p.fence("sfence", "va", upper_va)
        p.emit(SRET, to=pc)
        p.emit(split)
        frames(f"{name}/retried")
        p.read(f"{name}/retried/reload", va, 8 - low)
    return p.finish()


BUILDERS = {
    "shared_tags": _shared_tags,
    "execute_retry": _execute_retry,
    "gigapage_read_only": _gigapage_read_only,
    "split_store": _split_store,
}


def build(name: str, identity: int) -> Case:
    """Build one case; `identity` (1..2047) gives it a first word of its own."""
    if not 1 <= identity <= 2047:
        raise ValueError(f"trace identity {identity} is outside 1..2047")
    return BUILDERS[name](identity)


def write_case(directory: Path, filename: str, case: Case) -> Path:
    """Write one case for the engine to replay."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{filename}.S"
    path.write_text(case.render(), encoding="utf-8")
    return path
