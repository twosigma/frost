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

"""Expected values and reply checks for the traces in page_transitions.py.

The values here are literals, or byte arithmetic on literals. They do not use
the encoders, the page-table entries or either implementation's replies.

A Session watches both RVFI connections. The first replay of a case on each
connection takes that case's only slot, and every one of its replies is
checked before it is forwarded. The engine replays a failing trace twice more,
and appends CSR reads to the second rerun if the trace trapped. Reruns are
counted apart and cannot stand in for the first replay.

FROST and Sail differ in one place. For a store that faults on its upper page,
FROST checks both pages before writing, and Sail 0.16 writes the lower page
first. The session checks each side against its own lower image. It then
replaces the bytes that differ in Sail's reply so that the engine can compare
the rest of the trace. A reply that fails its own check is forwarded as is.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from testrig import page_transitions
from testrig.run_stats import clear_mem_data, set_rd_wdata
from testrig.rvfi_dii import decode_v2

SAIL = "Sail"
FROST = "FROST"
SIDES = (SAIL, FROST)

# sstatus in the S-mode handler: UXL = 2 and SPP = 1, interrupts disabled.
SSTATUS_FROM_SUPERVISOR = 0x2_0000_0100
# A saved PC is compared with the PC of the instruction that trapped last.
FAULT_PC = "PC of the faulting instruction"

# The engine's verdict on a trace whose replies all matched.
ENGINE_PASS = "+++ OK, passed 1 test."
ENGINE_FAIL = "*** Failed! Falsified (after 1 test):"
ENGINE_VERDICTS = "|".join(map(re.escape, (ENGINE_PASS, ENGINE_FAIL)))
# Replays of a failing trace after the first one, on each side.
ENGINE_RERUNS = 2

Expected = int | str


def _shared_tags() -> dict[str, tuple[Expected, Expected]]:
    """Return the A, B and restored-A values for all eight fence forms."""
    values: dict[str, Expected] = {}
    stored_a = 0x3A3A
    names = [
        f"{family}/{form}"
        for family in ("sfence", "sinval")
        for form in ("all", "va", "asid", "va_asid")
    ]
    for number, name in enumerate(names):
        stored_b = 0x5000 + number
        # Words are seeded once, so each round starts from the last one's store.
        values |= {
            f"{name}/warm/001": 0x11A1,
            f"{name}/warm/101": 0x11A1,
            f"{name}/b/101": 0x22B2,
            f"{name}/b/001": 0x22B2,
            f"{name}/stored_b/101": stored_b,
            f"{name}/stored_b/frame": stored_b,
            f"{name}/kept_a/frame": stored_a,
            f"{name}/a/101": 0x11A1,
            f"{name}/a/001": 0x11A1,
            f"{name}/kept_a/001": stored_a,
        }
        stored_a = 0x6000 + number
        values |= {
            f"{name}/stored_a/001": stored_a,
            f"{name}/stored_a/frame": stored_a,
            f"{name}/kept_b/frame": stored_b,
        }
    return {label: (value, value) for label, value in values.items()}


def _trap(label: str, cause: int, epc: Expected, tval: int) -> dict[str, Expected]:
    return {
        f"{label}/scause": cause,
        f"{label}/sepc": epc,
        f"{label}/stval": tval,
        f"{label}/sstatus": SSTATUS_FROM_SUPERVISOR,
    }


def _execute_retry() -> dict[str, tuple[Expected, Expected]]:
    """Return the fetch faults, the readable data and the retired markers."""
    values: dict[str, Expected] = {"before/001": 0x101, "before/101": 0x102}
    for tag in ("101", "001"):
        values |= _trap(f"refused/{tag}", 12, 0x0060_5020, 0x0060_5020)
        values[f"refused/{tag}/readable"] = 0x33C3
    values |= {
        "retried/001": 0x301,
        "after/101": 0x302,
        "data/101": 0x33C3,
        "data/001": 0x33C3,
        "data/frame": 0x33C3,
    }
    return {label: (value, value) for label, value in values.items()}


def _gigapage_read_only() -> dict[str, tuple[Expected, Expected]]:
    """Return the refused store, its unchanged frame and the permitted store."""
    guards = {"below": 0x4C4C, "above": 0x4D4D}
    values: dict[str, Expected] = {
        "first/writable": 0x3141_5926,
        "first/read_only": 0x3141_5926,
        **_trap("refused", 15, FAULT_PC, 0xC030_0020),
        # PPN 0x80000 with V, R, A and D set and W clear.
        "refused/leaf": 0x2000_00C3,
        "refused/word": 0x3141_5926,
        **{f"refused/{name}": value for name, value in guards.items()},
        "kept/read_only": 0x3141_5926,
        **_trap("misaligned", 13, FAULT_PC, 0x1_8030_0020),
        "second/read_only": 0x2718_2818,
        "second/word": 0x2718_2818,
        **{f"second/{name}": value for name, value in guards.items()},
    }
    return {label: (value, value) for label, value in values.items()}


def _little(data: bytes) -> int:
    return int.from_bytes(data, "little")


SPLIT_OLD_LOWER = bytes.fromhex("5e 41 42 43 44 45 46 47")
SPLIT_OLD_UPPER = bytes.fromhex("80 81 82 83 84 85 86 87")
SPLIT_DATA = bytes.fromhex("10 11 12 13 14 15 16 17")
# PPN 0x80a03 with, in order, V, W and D clear.
SPLIT_LEAVES = {"invalid": 0x2028_0CC6, "read_only": 0x2028_0CC3, "clean": 0x2028_0C47}


def split_images(low: int) -> tuple[bytes, bytes, bytes]:
    """Return FROST's and Sail's lower image at the fault, and the final upper."""
    written = SPLIT_OLD_LOWER[: 8 - low] + SPLIT_DATA[:low]
    return SPLIT_OLD_LOWER, written, SPLIT_DATA[low:] + SPLIT_OLD_UPPER[8 - low :]


def _split_store() -> dict[str, tuple[Expected, Expected]]:
    """Return each side's image at the fault and the common image after retry."""
    values: dict[str, tuple[Expected, Expected]] = {}
    guards = {"below": 0x3F3E_3D3C_3B3A_3938, "above": 0x8F8E_8D8C_8B8A_8988}
    for name in (
        "3+5/invalid",
        "1+7/read_only",
        "2+6/clean",
        "4+4/invalid",
        "5+3/read_only",
        "6+2/clean",
        "7+1/invalid",
        "3+5/read_only",
        "3+5/clean",
    ):
        low, refusal = int(name[0]), name.partition("/")[2]
        kept, written, upper = split_images(low)
        common: dict[str, Expected] = {
            **_trap(f"{name}/refused", 15, FAULT_PC, 0x0040_1000),
            f"{name}/refused/leaf": SPLIT_LEAVES[refusal],
            f"{name}/refused/upper": _little(SPLIT_OLD_UPPER),
            f"{name}/retried/lower": _little(written),
            f"{name}/retried/upper": _little(upper),
            f"{name}/retried/reload": _little(SPLIT_DATA),
        }
        for phase in ("refused", "retried"):
            common |= {f"{name}/{phase}/{key}": v for key, v in guards.items()}
        values |= {label: (value, value) for label, value in common.items()}
        values[f"{name}/refused/lower"] = (_little(written), _little(kept))
    return values


EXPECTED = {
    "shared_tags": _shared_tags(),
    "execute_retry": _execute_retry(),
    "gigapage_read_only": _gigapage_read_only(),
    "split_store": _split_store(),
}


@dataclass(frozen=True)
class Control:
    """One altered observation that the comparison must reject.

    A wire control alters the reply that both this check and the engine see,
    and it does so again in the engine's reruns, where the engine prints the
    field that differs. Otherwise only the copy checked here is altered,
    because the engine is given the projected value.
    """

    name: str
    case: str
    side: str
    label: str
    original: int
    forced: int
    wire: bool

    def witness(self, index: int, original: int) -> str:
        """Describe the altered reply and the real value it replaced."""
        return (
            f"page-transition control {self.name}: case={self.case} "
            f"side={self.side} index={index} label={self.label} "
            f"original={original:#x} forced={self.forced:#x}"
        )


CONTROLS = (
    # The leaf's old frame, as if the second tag had kept its translation.
    Control(
        "stale-tag", "shared_tags", FROST, "sfence/va_asid/b/001", 0x22B2, 0x11A1, True
    ),
    # A load page fault in place of the fetch page fault.
    Control("fetch-cause", "execute_retry", FROST, "refused/001/scause", 12, 13, True),
    # The refused data in memory, as if the read-only store had been written.
    Control(
        "refused-write",
        "gigapage_read_only",
        FROST,
        "refused/word",
        0x3141_5926,
        0x5A5A_1234,
        True,
    ),
    # Each side with the other one's lower image from the 3+5 split.
    Control(
        "split-frost",
        "split_store",
        FROST,
        "3+5/invalid/refused/lower",
        0x4746_4544_4342_415E,
        0x1211_1044_4342_415E,
        False,
    ),
    Control(
        "split-sail",
        "split_store",
        SAIL,
        "3+5/invalid/refused/lower",
        0x1211_1044_4342_415E,
        0x4746_4544_4342_415E,
        False,
    ),
)


class Primary:
    """Check and forward the replies of one case's only counted replay."""

    def __init__(
        self, case: page_transitions.Case, side: str, control: Control | None = None
    ) -> None:
        """Select one side's expected values."""
        self.case = case
        self.side = side
        self.control = control
        self.errors: list[str] = []
        self.received = 0
        self.traps = 0
        self.checked: list[str] = []
        self.projected: list[int] = []
        self.witnesses: list[str] = []
        self.complete = False
        self._expected = {
            label: pair[SIDES.index(side)]
            for label, pair in EXPECTED[case.name].items()
        }
        self._fault_pc = 0

    def _error(self, step: page_transitions.Step, message: str) -> None:
        where = step.label or step.instruction.text
        self.errors.append(
            f"{self.case.name} {self.side} [{self.received}] {where}: {message}"
        )

    def reply(self, raw: bytes) -> bytes:
        """Check one execution reply and return what the engine should see."""
        if self.received >= len(self.case.steps):
            self.received += 1
            self.errors.append(f"{self.case.name} {self.side}: extra reply")
            return raw
        step = self.case.steps[self.received]
        checked = raw
        control = self.control
        if control and control.side == self.side and control.label == step.label:
            original = decode_v2(BytesIO(raw)).rd_wdata
            checked = set_rd_wdata(raw, control.forced)
            self.witnesses.append(control.witness(self.received, original))
            if control.wire:
                raw = checked
        errors = len(self.errors)
        self._check(step, checked)
        # A wrong copy still leaves the real reply for the engine to compare.
        if len(self.errors) == errors or checked is not raw:
            raw = self._project(step, raw)
        self.received += 1
        return raw

    def _check(self, step: page_transitions.Step, raw: bytes) -> None:
        record = decode_v2(BytesIO(raw))
        fields = [
            ("trap", int(step.trap), record.trap),
            ("mode", step.mode, record.mode),
            ("pc", step.pc, record.pc_rdata),
            ("next pc", step.next_pc, record.pc_wdata),
        ]
        if not step.fetch_fault:
            fields.append(("instruction", step.instruction.word, record.insn))
        if step.trap:
            self.traps += 1
            self._fault_pc = step.pc
            fields.append(("destination", 0, record.rd_addr))
        if step.split_bytes:
            # Sail reports the bytes it wrote to the lower page.
            low = step.split_bytes if self.side == SAIL else 0
            fields += [
                ("write mask", (1 << low) - 1, record.mem_wmask),
                ("write data", _little(SPLIT_DATA[:low]), record.mem_wdata),
            ]
        if step.label:
            expected = self._expected.get(step.label)
            if expected is None:
                self._error(step, "observation has no expected value")
                return
            if isinstance(expected, str):
                expected = self._fault_pc
            fields += [
                ("destination", page_transitions.OBSERVED, record.rd_addr),
                ("value", expected, record.rd_wdata),
            ]
            self.checked.append(step.label)
        for name, expected_field, found in fields:
            if expected_field != found:
                self._error(step, f"{name} is {found:#x}, expected {expected_field:#x}")

    def _project(self, step: page_transitions.Step, raw: bytes) -> bytes:
        """Remove Sail's lower-page write from the two replies that show it."""
        if self.side != SAIL:
            return raw
        if step.split_bytes:
            projected = clear_mem_data(raw)
        elif step.label:
            sail, frost = EXPECTED[self.case.name][step.label]
            if sail == frost or not isinstance(frost, int):
                return raw
            if decode_v2(BytesIO(raw)).rd_wdata != sail:
                return raw
            projected = set_rd_wdata(raw, frost)
        else:
            return raw
        self.projected.append(self.received)
        return projected

    def finish(self) -> None:
        """Require every reply and every observation once the trace halts."""
        self.complete = True
        if self.received != len(self.case.steps):
            self.errors.append(
                f"{self.case.name} {self.side}: {self.received} replies, "
                f"expected {len(self.case.steps)}"
            )
        if self.checked != list(dict.fromkeys(self.checked)) or set(
            self.checked
        ) != set(self._expected):
            missing = sorted(set(self._expected) - set(self.checked))
            self.errors.append(
                f"{self.case.name} {self.side}: observations differ from the "
                f"expected list; missing {missing[:3]}"
            )


class Rerun:
    """Repeat a wire control's alteration without checking or counting it."""

    def __init__(self, control: Control, index: int) -> None:
        """Select the reply to alter."""
        self.control = control
        self.index = index
        self.received = 0

    def reply(self, raw: bytes) -> bytes:
        """Alter the selected reply."""
        if self.received == self.index:
            raw = set_rd_wdata(raw, self.control.forced)
        self.received += 1
        return raw

    def finish(self) -> None:
        """Nothing is recorded for a rerun."""


@dataclass
class Slot:
    """One case that must be replayed, and the control applied to it, if any."""

    case: page_transitions.Case
    control: Control | None = None
    primary: dict[str, Primary] = field(default_factory=dict)
    reruns: dict[str, int] = field(default_factory=dict)

    @property
    def name(self) -> str:
        """Name the trace file and the slot's results."""
        return self.control.name if self.control else self.case.name


def engine_reports(text: str) -> dict[str, str]:
    """Split the engine's log into its report on each trace file."""
    reports = {}
    for part in text.split("Reading trace from ")[1:]:
        path, _, report = part.partition("\n")
        reports[Path(path.strip()).stem] = report
    return reports


class Session:
    """Give every case one counted replay per side and collect the results."""

    def __init__(self, slots: Sequence[Slot]) -> None:
        """Index the slots by the first word, which no two cases share."""
        self.slots = {slot.case.words[0]: slot for slot in slots}
        if len(self.slots) != len(slots):
            raise ValueError("two cases have the same first word")
        self.unknown = dict.fromkeys(SIDES, 0)

    def begin(self, side: str, words: Sequence[int]) -> Primary | Rerun | None:
        """Take the slot for a request, or return None to forward it untouched."""
        slot = self.slots.get(words[0]) if words else None
        expected = slot.case.words if slot else []
        if slot is None or list(words[: len(expected)]) != expected:
            self.unknown[side] += 1
            return None
        if side in slot.primary or len(words) != len(expected):
            slot.reruns[side] = slot.reruns.get(side, 0) + 1
            control = slot.control
            if control is None or not control.wire or control.side != side:
                return None
            return Rerun(control, slot.case.index(control.label))
        slot.primary[side] = Primary(slot.case, side, slot.control)
        return slot.primary[side]

    def slot_errors(self, slot: Slot) -> list[str]:
        """Return the errors of one slot, including replays that never ran."""
        errors: list[str] = []
        for side in SIDES:
            primary = slot.primary.get(side)
            if primary is None or not primary.complete:
                errors.append(f"{slot.case.name} {side}: no complete replay")
            if primary is not None:
                errors += primary.errors
        return errors

    def errors(self, engine_log: str, engine_status: int) -> list[str]:
        """Return every reason the replays, or the controls, do not count."""
        errors = [
            f"{n} unknown {side} replays" for side, n in self.unknown.items() if n
        ]
        reports = engine_reports(engine_log)
        rejected = 0
        for slot in self.slots.values():
            report = reports.get(slot.name, "")
            fails = slot.control is not None and slot.control.wire
            rejected += fails
            if slot.control is not None:
                found = self._control_errors(slot, slot.control, report)
                errors += [f"control {slot.name}: {error}" for error in found]
            else:
                errors += self.slot_errors(slot)
            # The first verdict in a report is the one on the counted replay.
            verdict = ENGINE_FAIL if fails else ENGINE_PASS
            if re.findall(ENGINE_VERDICTS, report)[:1] != [verdict]:
                errors.append(f"{slot.name}: the engine did not report '{verdict}'")
            if slot.reruns != (dict.fromkeys(SIDES, ENGINE_RERUNS) if fails else {}):
                errors.append(f"{slot.name}: unexpected reruns {slot.reruns}")
        # The engine exits with the number of traces that failed.
        if engine_status != rejected:
            errors.append(f"engine exit status {engine_status}, expected {rejected}")
        return errors

    def _control_errors(self, slot: Slot, control: Control, report: str) -> list[str]:
        """Check that a control was rejected where, and only where, it applied."""
        problems = []
        witnesses = [w for p in slot.primary.values() for w in p.witnesses]
        index = slot.case.index(control.label)
        if witnesses != [control.witness(index, control.original)]:
            problems.append(f"expected one altered reply, found {witnesses}")
        expected = (
            f"{control.case} {control.side} [{index}] {control.label}: value is "
            f"{control.forced:#x}, expected {control.original:#x}"
        )
        if (found := self.slot_errors(slot)) != [expected]:
            problems.append(f"expected only '{expected}', found {found[:5]}")
        # The engine prints Sail's value first. Wire controls alter FROST's.
        mismatch = ("rd_wdata", f"{control.original:#x}", f"{control.forced:#x}")
        fields = re.findall(r"mismatch in field (\w+): (\w+) != (\w+)", report)
        # Compare the list, not the distinct values: another reply that differs
        # in the same way repeats the line and leaves the exit status as it was.
        if fields != ([mismatch] if control.wire else []):
            problems.append(f"unexpected mismatches in the engine's report: {fields}")
        return problems

    def summary(self) -> dict[str, dict[str, dict[str, int]]]:
        """Count what each side's counted replay did, per trace file."""
        return {
            slot.name: {
                side: {
                    "instructions": primary.received,
                    "traps": primary.traps,
                    "observations": len(primary.checked),
                    "projected": len(primary.projected),
                    "altered": len(primary.witnesses),
                }
                for side, primary in slot.primary.items()
            }
            for slot in self.slots.values()
        }

    def witnesses(self) -> list[str]:
        """Return the record of every altered reply."""
        return [
            witness
            for slot in self.slots.values()
            for primary in slot.primary.values()
            for witness in primary.witnesses
        ]

    def write(self, directory: Path) -> None:
        """Write one trace file per slot."""
        for slot in self.slots.values():
            page_transitions.write_case(directory, slot.name, slot.case)


def positive_session() -> Session:
    """Return one slot per case."""
    return Session(
        [
            Slot(page_transitions.build(name, identity))
            for identity, name in enumerate(page_transitions.BUILDERS, 1)
        ]
    )


def control_session() -> Session:
    """Return one slot per control, each with its own copy of the case."""
    return Session(
        [
            Slot(page_transitions.build(control.case, 0x100 + number), control)
            for number, control in enumerate(CONTROLS)
        ]
    )
