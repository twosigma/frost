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


"""Independent low RAM signatures for DDR translation and pointer programs."""

from collections.abc import Sequence

BASE = 0x18000
VA = 0x4000_0038
FRAME = 0x8110_0000
PPN = (FRAME >> 12) << 10
PAGE = 4096
OLD = 0x1122_3344
NEW = 0x5566_7788

# Each entry describes one executed body. Ranges are only used for bounded
# retry measurements, where a fixed number of elapsed cycles is not required.
Fields = list[tuple[str, int | range]]
Cases = dict[str, Fields]


def fault(cause: int, address: int, mode: int = 1) -> Fields:
    """Return the architectural trap tuple. The handler also compares the PC."""
    return [("cause", cause), ("tval", address), ("MPP", mode)]


def napot_cases() -> Cases:
    """Require both the supported store and a precise reserved-encoding trap."""
    return {
        "Svnapot store": [("destination +0x1010", 42), ("guard +0x8010", 0)],
        "Svnapot reserved": [
            ("cause", 15),
            ("tval", 0x40201010),
            ("destination after fault", 42),
            ("guard after fault", 0),
            ("ordinary frame", 0x55),
        ],
    }


def translation_cases() -> Cases:
    """Derive the visible translations from the mapping and invalidation scope."""
    cases: Cases = {
        "Profile X3": [("misa V", 1), ("vlenb", 32), ("satp", 0x8001_1000_0008_1000)]
    }
    for mode, privilege in ((1, "S"), (0, "U")):
        rw = PPN | (7 if mode else 0x17)
        for op, ad in (
            ("fetch", 128),
            ("load", 128),
            ("store", 128),
            ("store", 64),
            ("store", 0),
        ):
            pte = rw | (8 if op == "fetch" else 0)
            cause = {"fetch": 12, "load": 13, "store": 15}[op]
            fields = fault(cause, 0x4000_00C0 if op == "fetch" else VA, mode)
            fields.extend([("fault PTE", pte | ad), ("before repair", 0x314159)])
            if op != "store":
                fields.append(("retried " + op, 0x53 if op == "fetch" else 0x314159))
            fields.extend(
                [
                    ("physical data", 0x271828 if op == "store" else 0x314159),
                    ("repaired PTE", pte | 0xC0),
                ]
            )
            cases[f"Svade {privilege} {op} AD={ad:#x}"] = fields

    for level, pte in enumerate(((PPN + 1024) | 0xCF, 0x20401001, 0x20400C01)):
        cases[f"Ssccptr level {level}"] = [
            ("old data", OLD),
            ("old fetch", 0x31),
            ("new data", NEW),
            ("new fetch", 0x32),
            ("warm walks", 0),
            ("walk after fence", 1),
            ("published PTE", pte),
        ]

    # The unmodified scope should hit on FROST. The architectural minimum
    # only requires that the targeted translations change.
    for op in ("sfence", "sinval"):
        for page, asid in ((False, False), (False, True), (True, False), (True, True)):
            scope = f"{'VA' if page else 'x0'},{'ASID' if asid else 'x0'}"
            cases[f"Svinval {op}.vma {scope}"] = [
                ("old fetch", 0x31),
                ("old second ASID", OLD),
                ("old target", OLD),
                ("old neighbor", OLD),
                ("old global", OLD),
                ("new fetch", 0x32),
                ("new target", NEW),
                ("neighbor", OLD if page else NEW),
                ("global", OLD if page or asid else NEW),
                ("second ASID", OLD if asid else NEW),
            ]

    for op, cause in (("fetch", 12), ("load", 13), ("store", 15)):
        fields = fault(cause, 0x4000_00C0 if op == "fetch" else VA)
        pte = PPN | (0xCF if op == "fetch" else 0xC7)
        fields.extend(
            [
                ("invalid PTE", pte - 1),
                ("initial data", 0x2468),
                ("extra faults", range(2)),
                ("cycles", range(1, 10_001)),
            ]
        )
        if op != "store":
            fields.append(("retried " + op, 0x53 if op == "fetch" else 0x2468))
        fields.extend(
            [("physical data", 0x369C if op == "store" else 0x2468), ("valid PTE", pte)]
        )
        cases[f"Svvptc {op}"] = fields
    return cases


def alias_cases() -> Cases:
    """Track the one physical word shared by the three memory types."""
    cases: Cases = {
        "Svpbmt cached": [
            ("initial load", 0x456),
            ("store", 0x501),
            ("LR", 0x501),
            ("AMO old", 0x501),
            ("AMO result", 0x502),
        ]
    }
    value = 0x502
    for attr, name in ((1, "NC"), (2, "IO")):
        fields: Fields = [("load", value)]
        value = 0x501 + 16 * attr
        fields.append(("store", value))
        for cause in (5, 7):
            fields.extend(fault(cause, VA + attr * PAGE))
            fields.append(("fault sentinel", value))
        cases[f"Svpbmt {name}"] = fields
    cases["Svpbmt IO"].append(("cached reload", value))
    for attr, name in ((3, "reserved"), (1, "disabled NC"), (2, "disabled IO")):
        fields = []
        for cause in (13, 15):
            fields.extend(fault(cause, VA + attr * PAGE))
            fields.append(("fault sentinel", value))
        cases[f"Svpbmt {name}"] = fields
    cases["Svpbmt disabled IO"].extend([("left guard", 0x123), ("right guard", 0x789)])
    return cases


def pointer_cases() -> Cases:
    """Model effective privilege, then the prefix and suffix of a vector fault."""
    cases: Cases = {}
    for pmm, length in ((0, 0), (2, 7), (3, 16)):
        tag = 0xABCD if length == 16 else 0xAA00
        address = (tag << 48) | VA
        value = 0x700 + pmm
        fields: Fields = [("PMM", pmm), ("S load", value)]
        fields.extend(fault(13, address))
        fields.extend(fault(15, address))
        fields.append(("S store guard", value))
        fields.extend(fault(13, address, 3))
        if length:
            fields.extend([("MPRV U load", value), ("U load", value)])
        fields.extend(fault(13, address, 0))
        if length == 7:
            fields.extend(fault(13, (0x5A << 48) | VA, 0))
        cases[f"Ssnpm PMLEN {length}"] = fields

    for kind, pages in (("strided", [0, 1, 2, 3]), ("indexed", [3, 1, 2, 0])):
        for op in ("load", "store"):
            load = op == "load"
            fields = []
            if kind == "strided" and load:
                fields.extend([("PMM", 3), ("VL", 4)])
            fields.extend(fault(13 if load else 15, VA + 2 * PAGE, 0))
            lanes = list(range(0x41, 0x45))
            memory = list(range(0x81, 0x85))
            for stage, active, vstart in (("fault", [0], 2), ("restart", [2, 3], 0)):
                if stage == "restart":
                    memory[pages[0]] = 0xBAD
                for lane in active:
                    page_number = pages[lane]
                    if load:
                        lanes[lane] = memory[page_number]
                    else:
                        memory[page_number] = lanes[lane]
                fields.append((f"{stage} vstart", vstart))
                for place, values in (("v8", lanes), ("frame", memory)):
                    for i, value in enumerate(values):
                        fields.append((f"{stage} {place}[{i}]", value))
            cases[f"Supm {kind} {op}"] = fields
    return cases


def expected(program: str) -> Cases:
    """Return the full independent list of observations for this program."""
    if program == "napot":
        return napot_cases()
    assert program == "retry", f"unknown VM signature {program!r}"
    cases = translation_cases() | alias_cases() | pointer_cases()
    cases["Profile end"] = [("end pointer", BASE + 8 * sum(map(len, cases.values())))]
    return cases


def check(program: str, words: Sequence[int]) -> list[str]:
    """Check every doubleword and reject a short or extra record."""
    cases = expected(program)
    size = 2 * sum(map(len, cases.values()))
    assert len(words) == size, f"{program}: got {len(words)} words, expected {size}"
    passed = []
    i = 0
    for name, fields in cases.items():
        assert fields
        values = []
        for label, want in fields:
            got = words[i] | (words[i + 1] << 32)
            match = got in want if isinstance(want, range) else got == want
            assert match, f"{name} {label} +{i * 4:#x}: got {got:#x}, expected {want}"
            values.append(f"{label}={got:#x}")
            i += 2
        passed.append(f"{name} verified " + " ".join(values))
    return passed
