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

"""Independent X3 oracles for tests that need implementation-specific choices.

Only instruction locations and signature bounds come from the link. The
expected values, exception streams and permission cases are specified here.
"""

import re
from pathlib import Path

# Per attempt, list the operations that must succeed. The pinned sources
# issue a store, load and JALR in that order at levels 2, 1 and 0.
ACCESS = {
    "canonical": [""] * 3,
    "invalid_pte": [""] * 3,
    "nleaf_pte_level0": [""],
    "reserved_rwx_pte": ["", ""] * 3,
    "mprv": ["rwx"] * 3,
    "mxr": ["x", "rx"] * 3,
    "sum_set": ["rw", "", "r", "rw", "r"] * 3,
    "sum_unset": [""] * 15,
}
VM_SOURCES = {
    f"vm_{case}_{mode}_mode.S"
    for case in ACCESS
    for mode in ("S" if case.startswith("sum_") else "SU")
} | {"vm_mstatus_tvm_test.S", "vm_satp_access_tests.S"}


def hex_words(values: list[int]) -> list[str]:
    """Low word first, in the same order as the hardware signature reader."""
    return [f"{(v >> shift) & 0xFFFFFFFF:08x}" for v in values for shift in (0, 32)]


def vm_signature(name: str, symbols: dict[str, int], disasm: Path) -> list[str]:
    """Check every data and trap slot, including the unused tail."""
    if name not in VM_SOURCES:
        raise ValueError(f"No reviewed Sv39 oracle for {name}")
    code = [
        (int(match[1], 16), int(match[2], 16))
        for match in re.finditer(
            r"^\s*([0-9a-f]+):\s+([0-9a-f]{8})\s", disasm.read_text(), re.M
        )
        if symbols["main"] <= int(match[1], 16) < symbols["machine_trap"]
    ]

    def pcs(instruction: int) -> list[int]:
        return [pc for pc, word in code if word == instruction]

    exits = pcs(0x73)
    log: list[int] = []
    data = [0xCEED, 0xBEED]
    ra = 0

    def trap(cause: int, epc: int, tval: int = 0) -> None:
        log.extend((cause, epc, tval, ra))

    if name == "vm_mstatus_tvm_test.S":
        # M succeeds (SXL=UXL=2). S must trap at all four sites.
        data.extend((0xA00100000, 1))
        for opcode in (0x18029073, 0x1802B373, 0x1802A373, 0x12000073):
            trap(2, pcs(opcode)[-1], opcode)
        trap(9, exits[0])
    elif name == "vm_satp_access_tests.S":
        # Bare preserves PPN on X3. Sv39 exposes 44 PPN and nine ASID bits.
        mode = 8 << 60
        data = [1, 3, 3] * 2 + [mode, 0, mode]
        data.extend(mode | (1 << bit) for bit in range(44))
        data.extend((mode | ((1 << 44) - 1), mode, mode | ((1 << 53) - 1)))
        data.extend(mode | ((1 << bit) if bit < 53 else 0) for bit in range(44, 59))
        data.extend((0, 0x123456789ABC))
        trap(9, exits[0])
        for opcode in (0x18029073, 0x1802A073, 0x1802B073):
            trap(2, pcs(opcode)[2], opcode)
        trap(8, exits[1])
        trap(11, exits[2])
    else:
        case = name.removeprefix("vm_")[: -len("_S_mode.S")]
        va = 0x140000404 | (1 << 63 if case == "canonical" else 0)
        cause = 11 if case == "mprv" else 8 if name.endswith("_U_mode.S") else 9
        memory = 0xFFFFFFFFBEEFCAF2
        loaded = 0xBEED
        # These are sw a2,20(a5), lw a4,20(a5), jalr ra,a5 and ecall.
        attempts = zip(
            ACCESS[case],
            pcs(0x00C7AA23),
            pcs(0x0147A703),
            pcs(0x000780E7),
            exits,
            strict=True,
        )
        for index, (allowed, store, load, jump, exit_pc) in enumerate(attempts, 1):
            value = 16 * index
            if "w" in allowed:
                memory = value
            else:
                trap(15, store, va + 20)
            if "r" in allowed:
                loaded = memory
            else:
                trap(13, load, va + 20)
            ra = jump + 4
            if "x" in allowed:
                ra += 8
            else:
                trap(12, va, va)
            trap(cause, exit_pc)
            data.extend((value, loaded))

    sig_slots = (symbols["mtrap_sigptr"] - symbols["signature_x13_1"]) // 8
    reserved = (symbols["trap_log"] - symbols["mtrap_sigptr"]) // 8 - 1
    if len(data) > sig_slots or len(log) > 256:
        raise ValueError("Sv39 signature exceeds its allocation")
    canary = 0x0123456789ABCDEF
    return hex_words(
        [canary]
        + data
        + [0xCAFEBEEFCAFEBEEF] * (sig_slots - len(data))
        + [0xDEADBEEFDEADBEEF] * reserved
        + [canary]
        + log
        + [0] * (256 - len(log))
    )


def fli_h_signature(symbols: dict[str, int]) -> list[str]:
    """Zfa FLI.H table, including the two subnormals and index 29 overflow."""
    half = (
        0xBC00,
        0x0400,
        0x0100,
        0x0200,
        0x1C00,
        0x2000,
        0x2C00,
        0x3000,
        0x3400,
        0x3500,
        0x3600,
        0x3700,
        0x3800,
        0x3900,
        0x3A00,
        0x3B00,
        0x3C00,
        0x3D00,
        0x3E00,
        0x3F00,
        0x4000,
        0x4100,
        0x4200,
        0x4400,
        0x4800,
        0x4C00,
        0x5800,
        0x5C00,
        0x7800,
        0x7C00,
        0x7C00,
        0x7E00,
    )
    values: list[int] = []
    for bits in half:
        values.extend((0xFFFFFFFFFFFF0000 | bits, 0x60B5))
    one = 0xFFFFFFFFFFFF3C00
    values.extend((one, 0x62B5, one, 0xB5))
    values.extend(
        (2, symbols["fs_off"], 0xF41005D3, 2, symbols["reserved"], 0xF41015D3)
    )
    return hex_words(values)
