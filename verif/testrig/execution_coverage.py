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

"""Collect instruction and vector configuration coverage from TestRIG replies."""

import json
from collections import Counter
from pathlib import Path

from testrig.rvfi_dii import MODE_MACHINE, MODE_SUPERVISOR, RvfiRecord

OP_V = 0x57
OP_VE = 0x77
VECTOR_MEMORY_WIDTHS = {0: 8, 5: 16, 6: 32, 7: 64}
LMUL_EXPONENTS = {0: 0, 1: 1, 2: 2, 3: 3, 5: -3, 6: -2, 7: -1}
CAUSE_CSR = {MODE_MACHINE: 0x342, MODE_SUPERVISOR: 0x142}
VTYPE_CSR = 0xC21


def _configuration(vtype: int | None) -> str:
    if vtype is None:
        return "unknown"
    sew_code = (vtype >> 3) & 7
    exponent = LMUL_EXPONENTS.get(vtype & 7)
    if (
        vtype > 0xFF
        or sew_code > 3
        or exponent is None
        or sew_code > 3 + min(exponent, 0)
    ):
        return "vill"
    lmul = f"m{1 << exponent}" if exponent >= 0 else f"mf{1 << -exponent}"
    tail = "ta" if vtype & 0x40 else "tu"
    mask = "ma" if vtype & 0x80 else "mu"
    return f"e{8 << sew_code},{lmul},{tail},{mask}"


def _read_csr(record: RvfiRecord, csr: int | None) -> bool:
    insn = record.insn
    return (
        csr is not None
        and not record.trap
        and record.rd_addr != 0
        and insn >> 20 == csr
        and (insn & 0xFF07F) == 0x2073  # CSRRS rd, csr, x0
    )


class ExecutionCoverage:
    """Count FROST execution replies, keeping only aggregate bins."""

    def __init__(self, path: Path) -> None:
        """Initialize the counters for one connection."""
        self.path = path
        self.traces = 0
        self.traps = 0
        self.interrupt_marked = 0
        self.instruction_bytes: Counter[int] = Counter()
        self.trapped_opcodes: Counter[str] = Counter()
        self.trap_causes: Counter[str] = Counter()
        self.vector_configurations: Counter[str] = Counter()
        self.vector_operations: Counter[str] = Counter()
        self.start_trace()

    def start_trace(self) -> None:
        """Discard architectural context from the preceding reset."""
        self._vtype = "unknown"
        self._after_trap = False

    def reply(self, record: RvfiRecord) -> None:
        """Observe one non-halt RVFI packet."""
        insn = record.insn
        nbytes = 4 if insn & 3 == 3 else 2
        self.instruction_bytes[nbytes] += 1
        self.interrupt_marked += bool(record.intr)
        if self._after_trap and _read_csr(record, CAUSE_CSR.get(record.mode)):
            self.trap_causes[f"{record.rd_wdata:#x}"] += 1
        self._after_trap = bool(record.trap)
        opcode = insn & 0x7F
        if record.trap:
            self.traps += 1
            if nbytes == 2:
                self.trapped_opcodes[f"compressed:{insn & 3}/{insn >> 13 & 7}"] += 1
            else:
                self.trapped_opcodes[f"{opcode:#04x}"] += 1
        if nbytes == 2:
            return

        funct3 = (insn >> 12) & 7
        if opcode == OP_V and funct3 == 7:
            if not record.trap:
                self._vtype = _configuration(_vtype_immediate(insn))
                self.vector_configurations[self._vtype] += 1
            return
        if _read_csr(record, VTYPE_CSR):
            self._vtype = _configuration(record.rd_wdata)
        if opcode in (OP_V, OP_VE):
            funct6 = (insn >> 26) & 63
            form = f"{opcode:#04x}/f6={funct6:#04x}/f3={funct3}"
            # These forms use the rs1 field as an instruction selector.
            if (opcode, funct6, funct3) in ((OP_V, 0x12, 1), (OP_VE, 0x28, 2)):
                form += f"/selector={insn >> 15 & 31:#04x}"
        elif opcode in (0x07, 0x27) and funct3 in VECTOR_MEMORY_WIDTHS:
            width = VECTOR_MEMORY_WIDTHS[funct3]
            eew = str(width) if not insn & (1 << 28) else f"reserved:{width}"
            mop = (insn >> 26) & 3
            fields = ((insn >> 29) & 7) + 1
            # The unit-stride subopcode distinguishes whole-register, mask
            # and fault-only-first forms. Other modes use it as a register.
            unit = f"/umop={insn >> 20 & 31:#04x}" if mop == 0 else ""
            form = f"{opcode:#04x}/eew={eew}/mop={mop}/nf={fields}{unit}"
        else:
            return
        vm = (insn >> 25) & 1
        outcome = "trap" if record.trap else "retire"
        self.vector_operations[f"{form}/{self._vtype}/vm={vm}/{outcome}"] += 1

    def write(self) -> None:
        """Write counters after the monitor has stopped receiving replies."""
        summary = {
            "completed_traces": self.traces,
            "execution_replies": self.instruction_bytes.total(),
            "instruction_bytes": dict(self.instruction_bytes),
            "trap_replies": self.traps,
            "trapped_opcodes": self.trapped_opcodes,
            "trap_causes": self.trap_causes,
            "traps_without_cause_read": self.traps - self.trap_causes.total(),
            "interrupt_marked_replies": self.interrupt_marked,
            "vector_configurations": self.vector_configurations,
            "vector_operations": self.vector_operations,
        }
        self.path.write_text(
            json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def _vtype_immediate(insn: int) -> int | None:
    if insn >> 31 == 0:  # vsetvli
        return (insn >> 20) & 0x7FF
    if insn >> 30 == 3:  # vsetivli
        return (insn >> 20) & 0x3FF
    return None  # vsetvl; the rs2 value is absent from FROST's reply
