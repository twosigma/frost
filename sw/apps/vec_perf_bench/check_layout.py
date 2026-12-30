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

"""Compare a benchmark image with its unmodified reference image.

Run in the frost image:
    python3 sw/apps/vec_perf_bench/check_layout.py main.elf candidate.elf
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess

STRING_ENTRIES = {
    "memcmp_rvv",
    "strlen_rvv",
    "strchr_rvv",
    "strcpy_rvv",
    "memcpy_rvv",
    "memmove_rvv",
    "compare_v",
    "strlen_v",
    "strchr_v",
    "strcpy_v",
}
STRINGS = STRING_ENTRIES | {
    "memcmp_rvv_bulk",
    "strlen_rvv_bulk",
    "strchr_rvv_bulk",
    "strcpy_rvv_bulk",
}
FP_ENTRIES = {
    "gemm_v",
    "softmax_v",
    "saxpy_v",
}
FP_SYMBOLS = FP_ENTRIES | {
    "gemm_f32_tile4",
    "softmax_f32_group16_n64",
}
BLOCK_ENTRIES = {"daxpy_v", "popcount_v", "layernorm_v", "copy_m1_v", "copy_m8_v"}
SHORT_ENTRIES = BLOCK_ENTRIES | {"sum_v", "max_v", "set_v", "stride_v", "mac_i16_v"}
OVERRIDDEN_ENTRIES = STRING_ENTRIES | FP_ENTRIES | SHORT_ENTRIES
MOVED_SYMBOLS = STRINGS | FP_SYMBOLS | SHORT_ENTRIES
RETAINED_STRINGS = {name + "_layout" for name in OVERRIDDEN_ENTRIES}
UPDATED_KERNELS = {
    "dot_i8",
    "dot_u8",
    "dot_su8",
    "dot_i16",
    "dot_i32",
    "dot_i64",
    "dot_i8_vmacc",
    "dot_i16_vmacc",
    "dot_i32_vmacc",
    "dot_i32_rvv_vmacc",
    "dot_i32_rvv_vwmacc",
    "dot_i32_rvv_vwmul",
    "dot_i64_vmacc",
    "dot_f16_fma",
    "dot_f64_ord",
    "dot_f64_fma",
}
RELOCATED_CALLERS = {
    "copy_v": "memcpy_rvv",
    "move_v": "memmove_rvv",
}
VECTOR_OPCODES = {0x07, 0x27, 0x57}


def _jal_target(pc: int, insn: int, rd: int = 0) -> int | None:
    """Decode JAL only for the expected destination register."""
    if (insn & 0xFFF) != (rd << 7 | 0x06F):
        return None
    imm = (
        ((insn >> 31) & 1) << 20
        | ((insn >> 12) & 0xFF) << 12
        | ((insn >> 20) & 1) << 11
        | ((insn >> 21) & 0x3FF) << 1
    )
    if imm & (1 << 20):
        imm -= 1 << 21
    return pc + imm


def _matches_relocated_caller(
    before: bytes,
    after: bytes,
    address: int,
    old_target: int,
    new_target: int,
) -> bool:
    """Allow only `j <callee>` target relocations in a moved-callee wrapper."""
    pos = 0
    while pos < len(before):
        half = int.from_bytes(before[pos : pos + 2], "little")
        step = 2 if (half & 0x3) != 0x3 else 4
        if pos + step > len(before):
            return False
        if before[pos : pos + step] != after[pos : pos + step]:
            if step != 4:
                return False
            old_insn = int.from_bytes(before[pos : pos + 4], "little")
            new_insn = int.from_bytes(after[pos : pos + 4], "little")
            if (
                _jal_target(address + pos, old_insn) != old_target
                or _jal_target(address + pos, new_insn) != new_target
            ):
                return False
        pos += step
    return True


def _matches_vector_encoding_only(before: bytes, after: bytes) -> bool:
    """Allow only vector instruction encoding differences (e.g. LMUL changes)."""
    pos = 0
    while pos < len(before):
        half = int.from_bytes(before[pos : pos + 2], "little")
        step = 2 if (half & 0x3) != 0x3 else 4
        if pos + step > len(before):
            return False
        if before[pos : pos + step] != after[pos : pos + step]:
            if step != 4:
                return False
            old_insn = int.from_bytes(before[pos : pos + 4], "little")
            new_insn = int.from_bytes(after[pos : pos + 4], "little")
            old_op, new_op = old_insn & 0x7F, new_insn & 0x7F
            if old_op != new_op or old_op not in VECTOR_OPCODES:
                return False
        pos += step
    return True


def symbols(path: Path) -> dict[str, list[tuple[int, int, str]]]:
    """Read addresses and sizes, including local callbacks and data objects."""
    output = subprocess.check_output(
        ["riscv64-linux-nm", "-S", "-P", "--defined-only", str(path)], text=True
    )
    result = defaultdict(list)
    for line in output.splitlines():
        name, kind, address, *size = line.split()
        result[name].append((int(address, 16), int(size[0], 16) if size else 0, kind))
    return dict(result)


def sections(path: Path) -> dict[str, tuple[int, int, int]]:
    """Read each section's address, file offset, and size with objdump."""
    output = subprocess.check_output(
        ["riscv64-linux-objdump", "-h", str(path)], text=True
    )
    result = {}
    for line in output.splitlines():
        match = re.match(
            r"\s*\d+ (\S+)\s+([0-9a-f]+)\s+([0-9a-f]+)\s+[0-9a-f]+\s+([0-9a-f]+)",
            line,
        )
        if match:
            name, size, address, offset = match.groups()
            result[name] = int(address, 16), int(offset, 16), int(size, 16)
    return result


def contents(
    blob: bytes, table: dict[str, tuple[int, int, int]], address: int, length: int
) -> bytes:
    """Read an allocated symbol from the section containing its entire body."""
    for start, offset, size in table.values():
        if start <= address and address + length <= start + size:
            begin = offset + address - start
            return blob[begin : begin + length]
    raise ValueError(f"symbol outside image sections: {address:#x}+{length}")


def check(reference: Path, candidate: Path) -> dict:
    """Require unchanged addresses and unchanged non-string kernel bodies."""
    old, new = symbols(reference), symbols(candidate)
    failures = []
    for name, values in old.items():
        if name not in MOVED_SYMBOLS and [(a, s) for a, s, _ in values] != [
            (a, s) for a, s, _ in new.get(name, [])
        ]:
            failures.append(f"address or size changed: {name}")
    before, after = reference.read_bytes(), candidate.read_bytes()
    old_sections, new_sections = sections(reference), sections(candidate)
    str_start, _, str_size = new_sections[".text.vstr_early"]
    fp_start, _, fp_size = new_sections[".text.vdot_acc2"]
    for section_name, symbols_set, message in (
        (".text.vstr_early", STRINGS, "string entry outside appended section"),
        (".text.vdot_acc2", FP_SYMBOLS, "FP entry outside appended section"),
        (".text.vdot_acc2", SHORT_ENTRIES, "short entry outside appended section"),
    ):
        sec_start, _, sec_size = new_sections[section_name]
        for name in sorted(symbols_set):
            address = new[name][0][0]
            if not sec_start <= address < sec_start + sec_size:
                failures.append(f"{message}: {name}")
            if name in OVERRIDDEN_ENTRIES:
                expected = old.get(name + "_layout", old[name])[0][0]
                if new.get(name + "_layout", [(None,)])[0][0] != expected:
                    failures.append(f"original callback slot moved: {name}")
                if name in SHORT_ENTRIES:
                    alias = name + "_layout"
                    addr, size, _ = old.get(alias, old[name])[0]
                    if new.get(alias, [(None, None)])[0][:2] != (addr, size):
                        failures.append(f"retained callback size changed: {name}")
                    elif contents(before, old_sections, addr, size) != contents(
                        after, new_sections, addr, size
                    ):
                        failures.append(f"retained callback changed: {name}")
    unchanged = 0
    for name, values in old.items():
        if name in MOVED_SYMBOLS | RETAINED_STRINGS or name == "bench_workloads":
            continue
        for address, length, kind in values:
            if kind.lower() not in {"t", "w"} or not length:
                continue
            old_body = contents(before, old_sections, address, length)
            new_body = contents(after, new_sections, address, length)
            if old_body != new_body:
                callee = RELOCATED_CALLERS.get(name)
                if (
                    callee is not None
                    and len(values) == 1
                    and callee in old
                    and callee in new
                    and _matches_relocated_caller(
                        old_body,
                        new_body,
                        address,
                        old[callee][0][0],
                        new[callee][0][0],
                    )
                ):
                    unchanged += 1
                    continue
                if name == "add_v" and _matches_vector_encoding_only(
                    old_body, new_body
                ):
                    unchanged += 1
                    continue
                failures.append(f"kernel instructions changed: {name}")
            unchanged += 1
    if failures:
        raise ValueError("\n".join(failures))
    return {
        "reference_sha256": hashlib.sha256(before).hexdigest(),
        "candidate_sha256": hashlib.sha256(after).hexdigest(),
        "unchanged_non_string_symbols": len(
            old.keys() - MOVED_SYMBOLS - RETAINED_STRINGS
        ),
        "retained_string_slots": len(old.keys() & RETAINED_STRINGS),
        "unchanged_function_bodies": unchanged,
        "string_section_address": hex(str_start),
        "string_section_bytes": str_size,
        "fp_section_address": hex(fp_start),
        "fp_section_bytes": fp_size,
        "failures": [],
    }


def _callback_address(pc: int, target: int, rd: int = 12) -> bytes:
    """Encode the AUIPC and ADDI that load a callback argument."""
    delta = target - pc
    high = (delta + 0x800) & 0xFFFFF000
    low = (delta & 0xFFF) << 20
    return struct.pack("<II", high | rd << 7 | 0x17, low | rd << 15 | rd << 7 | 0x13)


def _relocate_callbacks(body: bytes, address: int, targets: dict[int, int]) -> bytes:
    """Change exactly one pointer per moved callback at instruction boundaries."""
    relocated = bytearray(body)
    remaining = targets.copy()
    pos = 0
    while pos < len(body):
        if body[pos] & 3 != 3:
            pos += 2
            continue
        if int.from_bytes(body[pos : pos + 2], "little") & 0xFFF == 0x617:
            pc = address + pos
            for old, new in targets.items():
                if body[pos : pos + 8] == _callback_address(pc, old):
                    if old not in remaining:
                        raise ValueError("duplicate vector callback relocation")
                    del remaining[old]
                    relocated[pos : pos + 8] = _callback_address(pc, new)
                    break
        pos += 4
    if remaining:
        raise ValueError("missing vector callback relocation")
    return bytes(relocated)


def _matches_copy_driver(
    expected: bytes,
    actual: bytes,
    address: int,
    vector_table: int,
    scalar: int,
    scalar_table: int,
    compare: int,
    compare_copy: int,
) -> bool:
    """After vector relocation, allow only the m8 scalar table and call."""
    # The m8 row loads a2, a1 and a0, sets the length and calls bench_pair.
    # The m1 row also uses the word loop and must keep the original address.
    if len(expected) != len(actual):
        return False
    for pos in range(0, len(expected) - 35, 2):
        pc = address + pos
        if expected[pos : pos + 8] != _callback_address(pc, vector_table):
            continue
        if expected[pos + 8 : pos + 16] != _callback_address(pc + 8, scalar, 11):
            continue
        call = pos + 32
        return (
            _jal_target(pc + 32, struct.unpack_from("<I", expected, call)[0], 1)
            == compare
            and _jal_target(pc + 32, struct.unpack_from("<I", actual, call)[0], 1)
            == compare_copy
            and expected[: pos + 8] == actual[: pos + 8]
            and actual[pos + 8 : pos + 16]
            == _callback_address(pc + 8, scalar_table, 11)
            and expected[pos + 16 : call] == actual[pos + 16 : call]
            and expected[call + 4 :] == actual[call + 4 :]
        )
    return False


def check_main_layout(reference: Path, candidate: Path) -> dict:
    """Preserve the admitted layout and instructions outside updated kernels."""
    old, new = symbols(reference), symbols(candidate)
    before, after = reference.read_bytes(), candidate.read_bytes()
    old_sections, new_sections = sections(reference), sections(candidate)
    failures = []
    unchanged = 0
    changed_kernels = []
    targets: dict[int, int] = {}
    start, _, size = new_sections[".text.vdot_acc2"]
    for name in sorted(BLOCK_ENTRIES):
        alias = name + "_layout"
        if alias in old or name not in old or old[name] == new.get(name):
            continue
        # Original local text becomes a global alias at the same address.
        [(address, length, kind)] = old[name]
        if kind != "t" or new.get(alias) != [(address, length, "T")]:
            failures.append(f"original callback slot changed: {name}")
            continue
        [(entry, count, binding)] = new[name]
        if binding != "T" or not (start <= entry < entry + count <= start + size):
            failures.append(f"invalid appended callback: {name}")
            continue
        targets[address] = entry
    paired = "bench_copy_pair" in new and "bench_copy_pair" not in old
    if paired:
        for name in ("copy_word_placements", "copy_m8_placements", "bench_copy_pair"):
            [(entry, length, _)] = new[name]
            if not (start <= entry < entry + length <= start + size):
                failures.append(f"copy comparison outside extension: {name}")
        targets[old["copy_m8_v"][0][0]] = new["copy_m8_placements"][0][0]
    for name in (".boot", ".rodata", ".data", ".sdata", ".text.vstr_early"):
        if name not in old_sections:
            continue
        address, _, length = old_sections[name]
        if length and contents(before, old_sections, address, length) != contents(
            after, new_sections, address, length
        ):
            failures.append(f"original section contents changed: {name}")
    for name, values in old.items():
        if values != new.get(name) and not (
            name in BLOCK_ENTRIES and values[0][0] in targets
        ):
            failures.append(f"original symbol moved or changed size: {name}")
            continue
        if paired and name == "copy_m8_v" and "copy_m8_v_layout" in old:
            # The single fixed copy has moved to the first matched slot.
            [(entry, count, binding)] = new[name]
            if (
                entry != new["m8_0"][0][0]
                or count != values[0][1]
                or binding != "T"
                or not (start <= entry < entry + count <= start + size)
            ):
                failures.append("invalid first matched m8 callback")
            continue
        for address, length, kind in values:
            if kind.lower() not in {"t", "w"} or not length:
                continue
            original = contents(before, old_sections, address, length)
            updated = contents(after, new_sections, address, length)
            if name == "bench_workloads" and targets:
                expected = _relocate_callbacks(original, address, targets)
                if paired:
                    if not _matches_copy_driver(
                        expected,
                        updated,
                        address,
                        new["copy_m8_placements"][0][0],
                        old["vperf_copy_word_s"][0][0],
                        new["copy_word_placements"][0][0],
                        old["bench_pair"][0][0],
                        new["bench_copy_pair"][0][0],
                    ):
                        failures.append("driver changed beyond the copy comparison")
                elif expected != updated:
                    failures.append(
                        "benchmark driver changed beyond callback addresses"
                    )
            elif original == updated:
                unchanged += 1
            elif name in UPDATED_KERNELS:
                changed_kernels.append(name)
            elif name == "main":
                # Only the final crypto call may target the appended driver.
                target = new["__wrap_bench_crypto"][0][0]
                previous = old["bench_crypto"][0][0]
                valid = False
                for offset in range(0, length - 3, 2):
                    a = int.from_bytes(original[offset : offset + 4], "little")
                    b = int.from_bytes(updated[offset : offset + 4], "little")

                    def destination(word: int) -> int:
                        immediate = (
                            (word >> 31) << 20
                            | (word >> 12 & 255) << 12
                            | (word >> 20 & 1) << 11
                            | (word >> 21 & 1023) << 1
                        )
                        if immediate & (1 << 20):
                            immediate -= 1 << 21
                        return address + offset + immediate

                    if (
                        (a & 0xFFF) == (b & 0xFFF) == 0xEF
                        and destination(a) == previous
                        and destination(b) == target
                    ):
                        valid = (
                            original[:offset] == updated[:offset]
                            and original[offset + 4 :] == updated[offset + 4 :]
                        )
                if not valid:
                    failures.append("original main changed beyond the extension call")
            else:
                failures.append(f"original instructions changed: {name}")
    if failures:
        raise ValueError("\n".join(failures))
    return {
        "original_symbols": len(old),
        "relocated_callback_arguments": len(targets),
        "unchanged_function_bodies": unchanged,
        "updated_kernels": sorted(changed_kernels),
        "string_section_address": hex(new_sections[".text.vstr_early"][0]),
        "reference_sha256": hashlib.sha256(before).hexdigest(),
        "candidate_sha256": hashlib.sha256(after).hexdigest(),
        "failures": [],
    }


def main() -> None:
    """Print the verified layout as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--main-layout", action="store_true")
    args = parser.parse_args()
    validator = check_main_layout if args.main_layout else check
    print(json.dumps(validator(args.reference, args.candidate), indent=2))


if __name__ == "__main__":
    main()
