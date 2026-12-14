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


r"""Independent X3 expectations for the DDR counter and supervisor probes.

Only addresses come from the linked program. All instruction encodings, event
totals, trap records, device responses and memory effects are specified here.
One body starts at an MRET and ends in an M trap, possibly via multiple SRETs.

Run all probes from the repository root with the environment in
verif/targets/rva23_non_h_tests.json under counter_trap_companion.

    FROST_RVA23_COUNTER_TRAPS=1 FROST_COCOTB_MEM_CONFIG=ddr \
    DDR_MODEL_BYTES=1073741824 \
    FROST_VERILATOR_EXTRA_ARGS="-DFROST_DDR_CAPACITY_LOG2_BYTES=30 -DFROST_WIDE_DDR_TEST" \
    ./scripts/frost.py cocotb rva23_priv_test
"""

from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass

SIGNATURE = 0x18000
SYMBOLS = (
    "vectors",
    "counted",
    "counters",
    "enables",
    "breakpoint",
    "wait_for_irq",
    "return_from_s",
    "compare_read",
    "compare_write",
    "timed_wait",
    "resume",
    "load_word",
    "store_word",
    "fault_exit",
)
U, S = 0, 1
IRQ = 1 << 63
MAX = (1 << 64) - 1
Fields = dict[str, int | None]


@dataclass
class Body:
    """Name one executed probe and its ordered XLEN observations."""

    extension: str
    name: str
    fields: Fields


def _machine(
    mode: int,
    pc: int,
    value: int | None,
    *,
    cause: int | None = None,
    tval: int = 0,
    status: int = 0,
) -> Fields:
    # Default exit is an ECALL in the expected return privilege.
    return dict(
        mcause=8 + mode if cause is None else cause,
        mepc=pc,
        mtval=tval,
        mstatus=(mode << 11) | status,
        a0=value,
    )


def _supervisor(
    base: int, cause: int, pc: int, tval: int, status: int, *, vector: int = 0
) -> Fields:
    offset = 4 * (cause & ~IRQ) if vector and cause & IRQ else 0
    return dict(
        entry=base + offset,
        stvec=base | vector,
        scause=cause,
        sepc=pc,
        stval=tval,
        sstatus=status,
    )


def _interrupt(
    base: int,
    vector: int,
    number: int,
    pc: int,
    pending: int,
    *,
    scountovf: int = 0,
    deadline: int | None = 0,
) -> Fields:
    # From S with SIE set, entry sets SPP and SPIE while clearing SIE.
    obs = _supervisor(base, IRQ | number, pc, 0, 0x120, vector=vector)
    obs.update(sip=pending, sie=0x2000 if number == 13 else 0x220, scountovf=scountovf)
    if number == 9:
        obs["stopei"] = 0x000B000B
    elif number == 5:
        obs.update(time=None, stimecmp=deadline, stimecmp_after=MAX)
    obs.update(sip_after=pending & ~(1 << number), scountovf_after=scountovf)
    return {f"irq{number}.{key}": value for key, value in obs.items()}


def _events(pc: dict[str, int]) -> Iterator[Body]:
    def counted(mode: int) -> Fields:
        return _machine(mode, pc["counted"] + 12, 0x33)

    # Each iteration retires a decrement and a branch, including the last
    # not-taken branch. One marker retires after the loop. ECALL does not.
    for name, mode, n, selected, inhibited in (
        ("S counting", S, 7, True, False),
        ("U deselected", U, 3, False, False),
        ("U counting", U, 3, True, False),
        ("U inhibited", U, 3, True, True),
    ):
        obs = counted(mode)
        obs.update(
            event3=0x4000000000000003 if selected else 0,
            event9=9,
            event10=0x400000000000000A,
            inhibit=0x208 if inhibited else 0x200,
            branches=n if selected and not inhibited else 0,
            cycles=0x99,
            retired=2 * n + 1,
        )
        yield Body("Zihpm", name, obs)

    for mode, selector in ((U, 0x6000000000000003), (S, 0x5000000000000003)):

        def state(count: int, overflow: bool, pending: bool) -> Fields:
            return dict(
                count=count,
                selector=selector | (1 << 63 if overflow else 0),
                scountovf=8 if overflow else 0,
                mip=0x2000 if pending else 0,
            )

        def delivery(overflow: bool) -> Fields:
            obs = _interrupt(
                pc["vectors"],
                0,
                13,
                pc["resume"],
                0x2000,
                scountovf=8 if overflow else 0,
            )
            obs.update(_machine(S, pc["resume"] + 4, 0x41, status=0x22))
            return obs | state(0, overflow, False)

        prefix = "S only" if mode else "U only"
        yield Body(
            "Sscofpmf",
            prefix + " filtered",
            counted(1 - mode) | state(MAX - 6, False, False),
        )
        yield Body("Sscofpmf", prefix + " wrap", counted(mode) | state(0, True, True))
        yield Body("Sscofpmf", prefix + " S clear", delivery(True))
        obs = counted(mode) | state(0, True, False)
        obs.update({"rearm." + k: v for k, v in state(0, False, False).items()})
        yield Body("Sscofpmf", prefix + " sticky OF", obs)
        obs = counted(mode) | state(0, True, True)
        obs.update({"clear_of." + k: v for k, v in state(0, False, True).items()})
        yield Body("Sscofpmf", prefix + " rearmed wrap", obs)
        yield Body("Sscofpmf", prefix + " pending without OF", delivery(False))


def _gates(pc: dict[str, int]) -> Iterator[Body]:
    for bit in range(32):
        address = pc["counters"] + 8 * bit
        # CSRRS a0, counter, x0. Only time is free-running.
        instruction = ((0xC00 + bit) << 20) | 0x2573
        implemented = (1 << bit) & 0x7FF
        for gates in range(4) if implemented else (3,):
            label = f"bit {bit} gates {gates:02b}"
            other = 1 << ((bit + 1) % 11)
            m = implemented if gates & 2 else other
            s = implemented if gates & 1 else other
            obs = _machine(S, pc["enables"] + 8, s)
            obs.update(mcounteren=m, scounteren=s)
            yield Body("Sscounterenw", label + " S write", obs)
            for mode in (U, S):
                allowed = bit <= 10 and (gates == 3 or (mode == S and gates == 2))
                if allowed:
                    obs = _machine(
                        mode, address + 4, None if bit == 1 else 0xABC0 + bit
                    )
                else:
                    obs = _machine(mode, address, 0x55, cause=2, tval=instruction)
                if bit == 1:
                    obs = {"before": None, **obs, "after": None}
                if (bit, gates, mode) == (31, 3, S):
                    obs.update(restore_m=0x7FF, restore_s=0x7FF, restore_inhibit=0)
                yield Body("Sscounterenw", label + (" S" if mode else " U"), obs)


def _privilege(pc: dict[str, int]) -> Iterator[Body]:
    bp = pc["breakpoint"]
    for vector in (0, 1):
        for delegated in (False, True):
            for mode, arg in ((S, 0x60), (U, 0x70)):
                name = f"EBREAK mode {mode} vector {vector}"
                if delegated:
                    # A synchronous trap always targets BASE. SRET restores
                    # SIE from SPIE, sets SPIE, clears SPP and resumes at +4.
                    obs = _supervisor(
                        pc["vectors"], 3, bp, bp, 0x100 if mode else 0x20, vector=vector
                    )
                    obs.update(
                        _machine(mode, bp + 8, arg + 1, status=0x20 if mode else 0x22)
                    )
                    yield Body("Sstvecd", name, obs)
                else:
                    obs = _machine(
                        mode, bp, arg, cause=3, tval=bp, status=0x20 if mode else 0x102
                    )
                    yield Body("Ss1p13", name, obs)
    wait = pc["wait_for_irq"]
    yield Body("Ss1p13", "masked SSIP", _machine(S, wait + 8, 0x81))
    for mode in (S, U):
        yield Body(
            "Ss1p13",
            "TW" if mode else "U WFI",
            _machine(
                mode,
                wait,
                0x80,
                cause=2,
                tval=0x10500073,
                status=1 << 21 if mode else 0,
            ),
        )
    for mode, entry, returned in ((S, 0x120, 0x200022), (U, 0, 0x20)):
        obs = _supervisor(pc["vectors"], 2, wait, 0x10500073, entry)
        obs.update(_machine(mode, wait + 8, 0x81, status=returned))
        yield Body("Ss1p13", f"delegated WFI mode {mode}", obs)

    # SRET takes the mode from SPP and restores SIE from SPIE. A denied
    # SRET retains the saved SPP and SPIE instead of consuming them.
    for mode, status in ((S, 0x22), (U, 0x20)):
        obs = _machine(mode, pc["resume"] + 4, 0xA1, status=status)
        yield Body("Ss1p13", f"SRET to mode {mode}", obs)
    for mode, status in ((S, 0x400120), (U, 0x120)):
        obs = _machine(
            mode, pc["return_from_s"], 0xA0, cause=2, tval=0x10200073, status=status
        )
        yield Body("Ss1p13", "TSR" if mode else "U SRET", obs)


def _timers(pc: dict[str, int]) -> Iterator[Body]:
    old, new = 0x6000111122223333, 0x7000444455556666
    for gates in range(8):
        # STIP follows an expired comparator regardless of the two
        # access gates, provided STCE selects it.
        settings: Fields = dict(
            stce=1 << 63 if gates & 4 else 0,
            mcounteren=2 if gates & 2 else 0,
            scounteren=2 if gates & 1 else 0,
            expired_stip=0x20 if gates & 4 else 0,
        )
        for mode in (U, S):
            allowed = mode == S and (gates & 6) == 6
            for write in (False, True):
                op = "compare_write" if write else "compare_read"
                arg = new if write else 0x55
                if allowed:
                    obs = _machine(mode, pc[op] + 4, new if write else old)
                else:
                    obs = _machine(
                        mode,
                        pc[op],
                        arg,
                        cause=2,
                        tval=0x14D51073 if write else 0x14D02573,
                    )
                if write:
                    obs["stimecmp"] = new if allowed else old
                    if (gates, mode) == (7, S):
                        obs.update(restore_m=0x7FF, restore_s=0x7FF)
                else:
                    if mode == U:
                        obs = settings | obs
                    obs["future_stip"] = 0
                yield Body("Sstc", f"{op} mode {mode} gates {gates:03b}", obs)

    target = pc["resume"]
    obs = {"before": None}
    obs.update(_interrupt(pc["vectors"], 0, 5, target, 0x20, deadline=None))
    obs.update(_machine(S, target + 4, 1, status=0x22))
    obs["after"] = None
    yield Body("Ss1p13", "WFI timer wake", obs)
    for vector in (0, 1):
        # Both sources are pending at MRET. SEI wins, then SRET sees STI
        # before the first resumed instruction can change a0.
        obs = {"mip_before": 0x220, "before": None}
        obs.update(_interrupt(pc["vectors"], vector, 9, target, 0x220))
        obs.update(_interrupt(pc["vectors"], vector, 5, target, 0x20))
        obs.update(_machine(S, target + 4, 0x91, status=0x22))
        obs.update(after=None, mip_after=0, stimecmp=MAX, stopei_after=0)
        yield Body("Sstc", f"SEI + STI vector {vector}", obs)


def _faults(pc: dict[str, int]) -> Iterator[Body]:
    def fault(cause: int, address: int, tval: int, arg: int) -> Fields:
        obs = _supervisor(pc["vectors"], cause, address, tval, 0x100)
        return obs | _machine(S, pc["fault_exit"], arg, status=0x100)

    for denied in (False, True):
        for op, cause, address, arg, result in (
            ("load", 13, pc["load_word"], 0x40001038, 0x1234567887654321),
            ("store", 15, pc["store_word"] + 4, 0x40001048, 0x40001048),
            ("split", 12, 0x40002FFE, 0x55, 0xA3),
        ):
            if denied:
                tval = 0x40003000 if op == "split" else arg
                obs = fault(cause, address, tval, arg)
            else:
                obs = _machine(S, address + 4, result)
            if op == "store":
                obs["memory"] = 0xDEADBEEF if denied else 0x5A5
            yield Body("Sstvala", op + (" fault" if denied else " control"), obs)
    for half, address in (("second", 0x40003000), ("first", 0x40002FFE)):
        obs = fault(12, 0x40002FFE, address, 0x55)
        yield Body("Sstvala", f"split {half} half non-executable", obs)


def expectations(pc: dict[str, int]) -> list[Body]:
    """Enumerate every expected probe in program order."""
    return [*_events(pc), *_gates(pc), *_privilege(pc), *_timers(pc), *_faults(pc)]


def compare(rows: list[Body], signature: list[int]) -> Counter[str]:
    """Check the complete record, including counts and the live time brackets."""
    size = 2 + sum(len(row.fields) for row in rows)
    assert rows and len(signature) == size + 2, (
        f"signature length {len(signature)} wanted {size + 2}"
    )
    assert signature[:4] == [len(rows), size, 1 << 21, 32], (
        f"bodies, words, misa.V, vlenb {signature[:4]} wanted {[len(rows), size, 1 << 21, 32]}"
    )
    counts: Counter[str] = Counter()
    at = 4
    for row in rows:
        label = f"{row.extension} {row.name}"
        actual = dict(
            zip(row.fields, signature[at : at + len(row.fields)], strict=True)
        )
        for field, expected in row.fields.items():
            if expected is not None:
                assert actual[field] == expected, (
                    f"{label} {field} got {actual[field]:#x} wanted {expected:#x} at word {at}. {actual}"
                )
        if "before" in actual:
            assert actual["before"] < actual["after"], f"{label} time stopped"
            if row.fields["a0"] is None:
                assert actual["before"] < actual["a0"] < actual["after"], (
                    f"{label} time outside bracket"
                )
            if "irq5.time" in actual:
                deadline = actual["irq5.stimecmp"]
                if row.fields["irq5.stimecmp"] is None:
                    assert deadline == actual["before"] + 5000, (
                        f"{label} wrong deadline"
                    )
                taken = actual["irq5.time"]
                assert actual["before"] < taken < actual["after"], (
                    f"{label} timer sample outside bracket"
                )
                assert taken >= deadline, f"{label} timer before deadline"
        at += len(row.fields)
        counts[row.extension] += 1
    return counts


def verify(
    lookup: Callable[[str], int | None], read: Callable[[int, int], list[int]]
) -> Counter[str]:
    """Resolve linked labels and check the low-BRAM copy after the completion fence."""
    addresses = {}
    for name in SYMBOLS:
        value = lookup(name)
        assert value is not None and 0x80000000 <= value < 0xC0000000, (
            f"missing DDR symbol {name}"
        )
        addresses[name] = value
    assert addresses["vectors"] % 64 == 4, "stvec test needs a nonzero low BASE bit"
    rows = expectations(addresses)
    words = read(SIGNATURE, 2 * (4 + sum(len(row.fields) for row in rows)))
    return compare(
        rows, [lo | (hi << 32) for lo, hi in zip(words[::2], words[1::2], strict=True)]
    )
