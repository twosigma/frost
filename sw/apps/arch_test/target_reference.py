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

The link supplies instruction, page-table, data and signature addresses.
Expected contents, exception streams and permission cases are specified here.
"""

import re
from pathlib import Path

# Sv39 leaf PTE bits 54..60 tested in ascending order with mstatus.YRGE clear.
PTE_RESERVED_BITS = tuple(range(54, 61))
PTE_RVY_LEAF_Y_BIT = 58


def pte_reserved_field_access(*, rvy: bool) -> list[str]:
    """Return allowed integer r/w/x ops for leaf PTE bits 54..60 with YRGE=0.

    Without RVY, bits 60:54 are reserved and every attempt must fault. With RVY,
    bit 58 (pte.y) is defined on a leaf PTE and does not fault ordinary integer
    loads, stores or fetches; bits 54, 55..57 (reserved while mstatus.YRGE is
    clear) and 59..60 still raise page faults.
    """
    return [
        "rwx" if (rvy and bit == PTE_RVY_LEAF_Y_BIT) else ""
        for bit in PTE_RESERVED_BITS
    ]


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
    # A/D = 10, 11, 01, 00. Svade traps skip the failing instruction.
    "A_and_D": ["rx", "rwx", "", ""] * 3,
    "reserved_rsw_pte": ["rwx"] * 9,
    # The mapping is unchanged across each ASID-specific fence. Retaining
    # a global translation and rewalking it give the same visible result.
    "res_global_pte": ["rwx"] * 6,
    "spage_access": [""] * 3,
    "sum_set_U_bit_unset": ["rwx", "r", "x"] * 3,
    # MPRV changes data permissions only. JALR uses the physical address.
    "mprv_U_set_sum_set": ["rwx"] * 3,
    "mprv_U_set_sum_unset": ["x"] * 3,
    "misaligned": [""] * 2,
    # Baseline without RVY; vm_signature selects RVY via pte_reserved_field_access.
    "pte_reserved_field": pte_reserved_field_access(rvy=False),
    "reserved_svpbmt": [""] * 3,  # PBMTE clear
    "reserved_svnapot": ["rwx"],  # N=1 and PPN[3:0]=8 is a 64 KiB leaf.
}
VM_MODES = {
    "spage_access": "U",
    "sum_set": "S",
    "sum_unset": "S",
    "sum_set_U_bit_unset": "S",
    "mprv_U_set_sum_set": "S",
    "mprv_U_set_sum_unset": "S",
    "pte_reserved_field": "S",
    "reserved_svpbmt": "S",
    "reserved_svnapot": "S",
}
VM_SOURCES = {
    f"vm_{case}_{mode}_mode.S" for case in ACCESS for mode in VM_MODES.get(case, "SU")
} | {
    "vm_mstatus_tvm_test.S",
    "vm_satp_access_tests.S",
    "vm_mprv_bare_mode.S",
    "vm_VA_all_zeros_S_mode.S",
    "vm_VA_all_ones_S_mode.S",
}


def hex_words(values: list[int]) -> list[str]:
    """Low word first, in the same order as the hardware signature reader."""
    return [f"{(v >> shift) & 0xFFFFFFFF:08x}" for v in values for shift in (0, 32)]


ZCMOP_SOURCES = {f"c.mop.{n}-01.S": n for n in range(1, 16, 2)}


def zcmop_signature(name: str, symbols: dict[str, int], disasm: Path) -> list[str]:
    """Check the seven C.MOP sites and the entire linked RV64 signature."""
    opcode = 0x6001 | (ZCMOP_SOURCES[name] << 7)
    sites = [
        int(match[1], 16)
        for match in re.finditer(
            rf"^\s*([0-9a-f]+):\s+{opcode:04x}\s", disasm.read_text(), re.M
        )
    ]
    # A missing instruction would preserve the register just like a C.MOP.
    # Each inst_i starts with the two-byte C.MV from x1.
    if sites != [symbols[f"inst_{i}"] + 2 for i in range(7)]:
        raise ValueError(f"Expected seven C.MOP sites in {name}")
    # TEST_CMOP_OP copies x1 into x[n] before each instruction. The store
    # must see that same pointer, including when x[n] is x1 itself.
    pointer = symbols["signature_x1_1"]
    begin = symbols["begin_signature"]
    if pointer != begin + 8 or symbols["end_signature"] != begin + 80:
        raise ValueError(f"Unexpected Zcmop signature layout in {name}")
    canary = 0x6F5CA309E7D4B281
    return hex_words([canary] + [pointer] * 7 + [canary, 0])


def expected_page_entries(case: str, user: bool, symbols: dict[str, int]) -> list[int]:
    """Return expected (slot PA, PTE) pairs independently of the traps."""
    # All regular data VAs have VPN[2:0] = 5,0,0, even with bit 63 set.
    # Flags are D,A,G,U,X,W,R,V from bit 7 through bit 0. The same setup
    # can serve multiple accesses, e.g. on either side of an ASID change.
    pages = {
        2: symbols["root_pt"] + 5 * 8,
        1: symbols["rvtest_slvl2_pg_tbl"],
        0: symbols["rvtest_slvl1_pg_tbl"],
    }
    flags = {
        "canonical": [0xCF],
        "invalid_pte": [0xCE],
        "nleaf_pte_level0": [0x01],
        "reserved_rwx_pte": [0xCD, 0xC5],
        "mprv": [0xCF],
        "mxr": [0xC9, 0xC9],
        "sum_set": [0xDF, 0xD9, 0xDB, 0xD7, 0xD3],
        "sum_unset": [0xDF, 0xD9, 0xDB, 0xD7, 0xD3],
        "A_and_D": [0x4F, 0xCF, 0x8F, 0x0F],
        "reserved_rsw_pte": [0x1CF, 0x2CF, 0x3CF],
        "res_global_pte": [0xEF],
        "spage_access": [0xCF],
        "sum_set_U_bit_unset": [0xCF, 0xC3, 0xC9],
        "mprv_U_set_sum_set": [0xDF],
        "mprv_U_set_sum_unset": [0xDF],
        "misaligned": [0xCF],
        "pte_reserved_field": [0xCF | (1 << n) for n in PTE_RESERVED_BITS],
        "reserved_svpbmt": [0xCF | (n << 61) for n in (1, 2, 3)],
        "reserved_svnapot": [(1 << 63) | (1 << 13) | 0xCF],
    }
    levels = {
        "nleaf_pte_level0": (0,),
        "misaligned": (2, 1),
        "pte_reserved_field": (2,),
        "reserved_svpbmt": (2,),
        "reserved_svnapot": (0,),
    }.get(case, (2, 1, 0))
    u_bit = 0x10 if user and case != "spage_access" else 0
    values: list[int] = []
    for level in levels:
        size = 4096 if case == "misaligned" else 4096 << (9 * level)
        ppn = (symbols["rvtest_data_1"] & -size) >> 2
        for bits in flags[case]:
            values.extend((pages[level], ppn | bits | u_bit))
    return values


def vm_signature(
    name: str, symbols: dict[str, int], disasm: Path, *, rvy: bool = True
) -> list[str]:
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
    entries: list[int] = []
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
    elif name == "vm_mprv_bare_mode.S":
        # MPP=S then U. The target adds eight to ra, skipping both
        # instructions of the signature update immediately after JALR.
        data.extend((16, 16, 32, 32))
        first, second = exits
        for store, load, jump, exit_pc in zip(
            pcs(0x00C7AA23),
            pcs(0x0147A703),
            pcs(0x000780E7),
            (first, second),
            strict=True,
        ):
            if not store < load < jump < exit_pc:
                raise ValueError("Unexpected Bare access sequence")
            ra = jump + 12
            trap(11, exit_pc)
    elif name.startswith("vm_VA_all_"):
        # The first page maps a word at 0 or a byte at -1. After remapping,
        # address 0 executes nop/addi/jr, while -4 executes only jr.
        first, second = exits
        zero = name == "vm_VA_all_zeros_S_mode.S"
        slot = symbols["rvtest_slvl1_pg_tbl"] + (0 if zero else 511 * 8)
        for label, bits in (
            ("rvtest_data_1_l0_rw", 0xC7),
            ("rvtest_data_1_l0_x", 0xC9),
        ):
            entries.extend((slot, (symbols[label] >> 2) | bits))
        (store,) = pcs(0x00C7A023 if zero else 0x00C78023)
        (load,) = pcs(0x0007A703 if zero else 0x0007C703)
        (jump,) = pcs(0x000780E7)
        if not store < load < first < jump < second:
            raise ValueError("Unexpected VA boundary access sequence")
        data.extend((16, 16))
        trap(9, first)
        ra = jump + (12 if zero else 4)
        trap(9, second)
    else:
        case = name.removeprefix("vm_")[: -len("_S_mode.S")]
        va = 0x140000404
        if case == "canonical":
            va |= 1 << 63
        elif case in ("misaligned", "reserved_svnapot"):
            va = 0x140000000
            page = symbols["rvtest_data_1"]
            if case == "misaligned" and (page % 4096 or page % (1 << 21) == 0):
                raise ValueError("Expected a misaligned superpage")
            if case == "reserved_svnapot" and page % (1 << 16):
                raise ValueError("Expected a 64 KiB aligned NAPOT region")
        cause = (
            11 if case.startswith("mprv") else 8 if name.endswith("_U_mode.S") else 9
        )
        entries = expected_page_entries(case, name.endswith("_U_mode.S"), symbols)
        memory = 0xFFFFFFFFBEEFCAF2
        loaded = 0xBEED
        allowed_ops = (
            pte_reserved_field_access(rvy=rvy)
            if case == "pte_reserved_field"
            else ACCESS[case]
        )
        # These are sw a2,20(a5), lw a4,20(a5), jalr ra,a5 and ecall.
        attempts = zip(
            allowed_ops,
            pcs(0x00C7AA23),
            pcs(0x0147A703),
            pcs(0x000780E7),
            exits,
            strict=True,
        )
        previous = symbols["main"] - 1
        for index, (allowed, store, load, jump, exit_pc) in enumerate(attempts, 1):
            if not previous < store < load < jump < exit_pc:
                raise ValueError(f"Unexpected access sequence in {name}")
            previous = exit_pc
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
    if len(data) > sig_slots or len(entries) > reserved or len(log) > 256:
        raise ValueError("Sv39 signature exceeds its allocation")
    canary = 0x0123456789ABCDEF
    return hex_words(
        [canary]
        + data
        + [0xCAFEBEEFCAFEBEEF] * (sig_slots - len(data))
        + entries
        + [0xDEADBEEFDEADBEEF] * (reserved - len(entries))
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
