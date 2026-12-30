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

"""Independent X3 DDR expectations for rva23_priv_test's optional companion.

Each body is one CSR access, one settled interrupt-file observation or one
Sv39-to-Bare transition. The signature includes trap metadata and both sides
of each change, so even an unexpected successful access is observable.
"""

from collections import Counter
from collections.abc import Iterator, Mapping

from config import RVY
from cocotb_tests.imsic.imsic_model import (
    EIDELIVERY,
    EIE0,
    EIP0,
    EITHRESHOLD,
    MASK64,
    InterruptFile,
    topei_value,
)

ADDRESS = 0x18000
# Fast Python compares these requirements with the profile manifest. Keep
# the simulator independent of the configuration and Sail tooling.
X3_ARGS = (
    "-GVECTOR=1",
    "-GVLEN=256",
    "-GVECTOR_ADVERTISE=1",
    "-GMISALIGNED_HW=1",
    "-GENABLE_CACHED_TIER=1",
    "-DFROST_DDR_CAPACITY_LOG2_BYTES=30",
    "-GDDR_MODEL_BYTES=1073741824",
    "-DFROST_WIDE_DDR_TEST",
)
SE = 1 << 63
TIDC = 1 << 3
MSTATEEN0_BASE = 0xDC00_0000_0000_0000
MSTATEEN0 = MSTATEEN0_BASE | (TIDC if RVY else 0)
# Extension, body name and ordered architectural observations.
Record = tuple[str, str, dict[str, int]]


def _mstateen0_mask(*, rvy: bool) -> int:
    """Return the writable mstateen0 mask (adding TIDC bit 3 under RVY)."""
    return MSTATEEN0_BASE | (TIDC if rvy else 0)


def check_profile(app: str | None, env: Mapping[str, str]) -> None:
    """Require the selected program and the full X3 aperture and core configuration."""
    assert app == "rva23_priv_test" and env.get("FROST_COCOTB_MEM_CONFIG") == "ddr"
    assert int(env.get("COCOTB_NUM_RUNS", "1")) > 0
    args = env["FROST_VERILATOR_EXTRA_ARGS"].split()
    # The runner appends external overrides after the registry's defaults.
    effective = {arg.partition("=")[0]: arg for arg in args}
    for arg in (*X3_ARGS, "--assert"):
        assert effective.get(arg.partition("=")[0]) == arg, f"Missing X3 setting {arg}"


def _probe(
    csr: int, allowed: bool, source: int, previous: int, user: bool = False
) -> dict[str, int]:
    """Predict the CSR instruction, delegated trap and following ECALL into M."""
    # CSRRW a0,csr,a0 except for the read-only STOPI (CSRRS a0,csr,x0).
    instruction = (csr << 20) | (0x02573 if csr == 0xDB0 else 0x51573)
    return {
        "traps": int(not allowed),
        "scause": 0 if allowed else 2,
        "stval": 0 if allowed else instruction,
        "sepc offset": 0,
        "SPP": int(not allowed and not user),
        "mcause": 8 if user else 9,
        "mepc offset": 4,
        "a0": previous if allowed else source,
    }


def _machine_gates(*, rvy: bool = RVY) -> Iterator[Record]:
    mstateen0 = _mstateen0_mask(rvy=rvy)
    # The required bit numbers are independent of the program's CSR masks.
    probes = (
        # Name, CSR, required enables, attempted value, old value, denied/allowed state.
        ("senvcfg", 0x10A, (62,), 1, 0, (0, 1)),
        ("siselect", 0x150, (60,), 0x72, 0x70, (0x70, 0x72)),
        ("sireg priority", 0x151, (60, 59), MASK64, 0, (0, 0)),
        ("sireg EIE", 0x151, (60, 58), 0x20, 8, (8, 0x20)),
        ("stopi", 0xDB0, (59,), MASK64, 0x10001, None),
        ("stopei", 0x15C, (58,), 0, topei_value(3), (8, 0)),
    )
    # Expected mstateen0 readback. Repeat the full grant in U.
    for mode, setting, grant in (
        ("S", "off", 0),
        ("S", "ENVCFG", 1 << 62),
        ("S", "CSRIND", 1 << 60),
        ("S", "AIA", 1 << 59),
        ("S", "IMSIC", 1 << 58),
        ("S", "CSRIND+AIA", 0x18 << 56),
        ("S", "CSRIND+IMSIC", 0x14 << 56),
        ("S", "all", mstateen0),
        ("S", "revoked", 0),
        ("U", "all", mstateen0),
    ):
        user = mode == "U"
        for name, csr, required, source, previous, after in probes:
            allowed = not user and all(grant & (1 << bit) for bit in required)
            fields = {"mstateen0": grant} if csr == 0x10A else {}
            fields.update(_probe(csr, allowed, source, previous, user))
            if after is not None:
                fields["post"] = after[allowed]
            yield "Smstateen", f"{mode} {setting} {name}", fields
    yield "Smstateen", "odd EIP", {**_probe(0x151, False, MASK64, 0), "siselect": 0x81}


def _nested_gates(*, rvy: bool = RVY) -> Iterator[Record]:
    mstateen0 = _mstateen0_mask(rvy=rvy)
    sstateen0_all = TIDC if rvy else 0
    for setting, pattern in (
        ("off", 0),
        ("SE0", 1),
        ("SE1", 2),
        ("SE2", 4),
        ("SE3", 8),
        ("all", 15),
        ("revoked", 0),
    ):
        for n in range(4):
            enabled = bool(pattern & (1 << n))
            mask = mstateen0 if n == 0 else SE
            value = mask if pattern == 15 else SE if enabled else 0
            sstateen = sstateen0_all if (n == 0 and pattern == 15) else 0
            yield (
                "Ssstateen",
                f"{setting} S sstateen{n}",
                {
                    "mstateen": value,
                    **_probe(0x10C + n, enabled, MASK64, 0),
                    "sstateen": sstateen,
                },
            )
            if pattern == 15:
                yield (
                    "Ssstateen",
                    f"U sstateen{n}",
                    {
                        **_probe(0x10C + n, False, MASK64, 0, user=True),
                        "sstateen": sstateen,
                    },
                )
                for mode in ("S", "U"):
                    yield (
                        "Ssstateen",
                        f"{mode} mstateen{n}",
                        {
                            **_probe(0x30C + n, False, 0, mask, user=mode == "U"),
                            "mstateen": mask,
                        },
                    )


def _delivery(supervisor: bool) -> Iterator[Record]:
    extension, low, high, major = (
        ("Ssaia", 7, 53, 9) if supervisor else ("Smaia", 5, 41, 11)
    )
    file = InterruptFile(num_ids=63, aplic_delivery=True)
    file.msi(high)
    file.msi(low)
    both = (1 << low) | (1 << high)
    count = claim = 0
    # Describe the masks at each sample. Compute the trap and winner with
    # the IMSIC block model at steady state, without consulting the trace.
    for name, delivery, threshold, enabled, local, global_ie in (
        ("delivery off", 0, 0, both, True, True),
        ("equal threshold", 1, low, both, True, True),
        ("local mask", 1, high, both, False, True),
        ("global mask", 1, high, both, True, False),
        ("first claim", 1, high, both, True, True),
        ("identity mask", 1, 0, 1 << low, True, True),
        ("second pending", 1, 0, both, True, False),
        ("second claim", 1, 0, both, True, True),
        ("software pending", 1, 0, both, True, False),
        ("software clear", 1, 0, both, True, False),
    ):
        file.write(EIDELIVERY, 0, delivery)
        file.write(EITHRESHOLD, 0, threshold)
        file.write(EIE0, 0, enabled)
        if name == "software pending":
            file.write(EIP0, 0, 1 << high)
        if name == "software clear":
            file.write(EIP0, ~(1 << high), 0)
        if file.next_line(0) and local and global_ie:
            file.top_q = file.top()
            claim = file.claim()
            count += 1
        line = file.next_line(0)
        topi = (major << 16) | 1
        fields = {
            "eidelivery": file.read(EIDELIVERY),
            "eithreshold": file.read(EITHRESHOLD),
            "eie": file.read(EIE0),
            "eip": file.read(EIP0),
            "iselect": EIP0,
            "topei": topei_value(file.top()),
            "ip": line << major,
            "ie": int(local) << major,
            "global IE": int(global_ie) << (1 if supervisor else 3),
            "topi": topi if line and local else 0,
            "traps": count,
            "cause": (1 << 63) | major if count else 0,
            "trap status": (0x120 if supervisor else 0x1880) if count else 0,
            "trap topi": topi if count else 0,
            "claim": claim,
        }
        if name == "software clear":
            fields["empty claim"] = 0
        yield extension, name, fields


def records(*, rvy: bool = RVY) -> Iterator[Record]:
    """Yield all expected bodies and the uncounted profile and exit checks."""
    yield (
        "",
        "X3",
        {
            "misa V bit": 1 << 21,
            "vlenb": 32,
            "medeleg": 4,
            "mideleg": 2,
            **{f"mstateen{i} reset": 0 for i in range(4)},
        },
    )
    yield from _machine_gates(rvy=rvy)
    yield from _nested_gates(rvy=rvy)
    yield from _delivery(False)
    yield "", "delegation", {"mideleg": 1 << 9}
    yield from _delivery(True)
    yield "", "S delivery exit", {"mcause": 9, "external pending": 0}
    for n in range(2):
        yield (
            "Svbare",
            f"transition {n}",
            {
                "Sv39 satp": 0x8000_0000_0008_1000,
                "translated load": 0xFEDC_BA98_7654_3210 if n == 0 else 0x55550000,
                "translated fetch": 0x52,
                "translated store": 0x55550000 + n,
                "Bare load": 0x1234_5678_8765_4321 if n == 0 else 0xAAAA0000,
                "Bare fetch": 0x31,
                "Bare satp": 0,
                "physical store": 0xAAAA0000 + n,
                "other frame": 0x55550000 + n,
            },
        )
    yield (
        "",
        "Bare exit",
        {
            "mcause": 9,
            "satp": 0,
            "physical frame": 0xAAAA0001,
            "translated frame": 0x55550001,
        },
    )


DWORDS = sum(len(fields) for _, _, fields in records())
SIGNATURE_WORDS = 2 * (DWORDS + 1)


def check_signature(words: list[int], *, rvy: bool = RVY) -> dict[str, int]:
    """Check the length-prefixed BRAM signature and report completed body counts."""
    assert len(words) == SIGNATURE_WORDS, f"Wrong signature size {len(words)} words"
    values = [lo | (hi << 32) for lo, hi in zip(words[::2], words[1::2], strict=True)]
    assert values[0] == DWORDS, f"Program wrote {values[0]} dwords, expected {DWORDS}"
    counts: Counter[str] = Counter()
    index = 1
    for extension, name, fields in records(rvy=rvy):
        for field, expected in fields.items():
            actual = values[index]
            assert actual == expected, (
                f"{extension} {name} {field} at dword {index} "
                f"got {actual:#x}, expected {expected:#x}"
            )
            index += 1
        if extension:
            counts[extension] += 1
    return dict(counts)
