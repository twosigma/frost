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


"""Seeded RV64Y register traces in Integer Pointer Mode.

RVFI-DII reports the address of a capability register. Follow the producers
with integer reads so metadata and tags reach the ordinary result comparison.
All operands are initialized in the trace. No instruction writes ddc.
"""

import random
from pathlib import Path

# Bits returned by YPERMR, including bits that read as one. Clearing a
# prerequisite also removes the permissions which depend on it.
ROOT_PERMS = 0xFF_FFFF
PERMISSION_LOSSES = {
    1: 1 | (1 << 3),  # clearing W implies loss of SL
    1 << 5: (1 << 5) | 0b1110,  # clearing C implies loss of LM, LG and SL
    1 << 17: (1 << 17) | (1 << 16),  # clearing X implies loss of ASR
    1 << 18: (1 << 18) | 0b110,  # clearing R implies loss of LM and LG
    1 << 6: 1 << 6,  # software-defined
}


def trace(rng: random.Random, index: int) -> list[str]:
    """Generate an exact bound, narrow the authority and try invalid derivations."""
    lines = [".noshrink"]
    root, cap, tmp, value, sealed, result = rng.sample(range(1, 32), 6)
    # Both operands fit ADDI. The full interval fits the explicit mantissa
    # at exponent zero, even with an unaligned base.
    base = rng.randrange(1, 2048)
    length = rng.randrange(1, 2047)
    mask = tuple(PERMISSION_LOSSES)[index % len(PERMISSION_LOSSES)]
    perms = ROOT_PERMS & ~PERMISSION_LOSSES[mask]

    def emit(word: int, name: str, expected: int | None = None) -> None:
        lines.append(f".4byte {word:#010x} # {name}")
        lines.append(f'.assert trap == 0 "{name} retires"')
        if expected is not None:
            lines.append(f'.assert rd_wdata == {expected:#x} "{name} result"')

    def load(n: int) -> None:
        if n < 2048:
            emit(n << 20 | tmp << 7 | 0x13, f"addi x{tmp}, x0, {n}", n)
        else:
            emit(n | tmp << 7 | 0x37, f"lui x{tmp}, {n >> 12}", n)

    def op(name: str, fun: int, rd: int, rs1: int, rs2: int) -> None:
        word = fun << 25 | rs2 << 20 | rs1 << 15 | rd << 7 | 0x7B
        if name == "yseale":
            operands = f"x{rd}, x{rs2}"
        else:
            operands = f"x{rd}, x{rs1}, x{rs2}"
        emit(word, f"{name} {operands}")

    def read(name: str, field: int, src: int, expected: int | None = None) -> None:
        word = 0xF400007B | field << 20 | src << 15 | result << 7
        emit(word, f"{name} x{result}, x{src}", expected)

    emit(0x03F02073 | root << 7, f"csrr x{root}, 0x03f", 0)
    read("ytagr", 4, root, 1)
    read("yhir", 7, root, 0xF01F_F800_0000_0000)
    read("ypermr", 1, root, ROOT_PERMS)
    read("ylenr", 3, root, (1 << 64) - 1)
    load(base)
    op("yaddrw", 0x0B, cap, root, tmp)
    load(length)
    if index % 2:
        op("ybndsrw", 0x23, cap, cap, tmp)
    else:
        op("ybndsw", 0x1B, cap, cap, tmp)
    read("ytagr", 4, cap, 1)
    read("ybaser", 0, cap, base)
    read("ylenr", 3, cap, length)
    read("ytopr", 2, cap, base + length)
    read("yhir", 7, cap)
    load(length + 1)
    op("ybndsw", 0x1B, value, cap, tmp)
    read("ytagr", 4, value, 0)
    load(mask)
    op("ypermc", 0x13, cap, cap, tmp)
    read("ypermr", 1, cap, perms)
    read("ytagr", 4, cap, 1)
    read("ymoder", 6, cap, int(mask != 1 << 17))
    op("yseale", 0x17, sealed, 0, cap)
    read("ytyper", 5, sealed, 1)
    read("ytagr", 4, sealed, 1)
    op("yseale", 0x17, value, 0, sealed)
    read("ytagr", 4, value, 0)
    op("yunseals", 0x07, value, root, sealed)
    read("ytyper", 5, value, 0)
    read("ytagr", 4, value, 1)
    read("ypermr", 1, value, perms)
    op("yunseals", 0x07, value, sealed, sealed)
    read("ytagr", 4, value, 0)
    # YHIW reconstructs the bits, never the tag. Only a valid authority
    # can rebuild this capability. An integer write loses the metadata.
    read("yhir", 7, cap)
    op("yhiw", 0x01, value, cap, result)
    read("ytagr", 4, value, 0)
    op("ybld", 0x0F, sealed, cap, root)
    read("ytagr", 4, sealed, 0)
    op("ybld", 0x0F, value, root, value)
    read("ytagr", 4, value, 1)
    read("ylenr", 3, value, length)
    emit(value << 15 | value << 7 | 0x13, f"addi x{value}, x{value}, 0", base)
    read("ytagr", 4, value, 0)
    read("yhir", 7, value, 0)
    # An odd length above the exponent-zero limit must be rounded.
    load(4096)
    emit(1 << 20 | tmp << 15 | tmp << 7 | 0x13, f"addi x{tmp}, x{tmp}, 1", 4097)
    op("ybndsw", 0x1B, value, root, tmp)
    read("ytagr", 4, value, 0)
    op("ybndsrw", 0x23, value, root, tmp)
    read("ytagr", 4, value, 1)
    # A 14-bit RV64 mantissa reserves three low bits for the exponent
    # here, so the next representable top above 4097 is 4104.
    read("ylenr", 3, value, 4104)
    read("yhir", 7, value)
    return lines


def write_tests(directory: Path, count: int, seed: int) -> list[Path]:
    """Write self-contained traces for QuickCheckVEngine directory replay."""
    rng = random.Random(seed)
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for index in range(count):
        path = directory / f"capabilities_{seed}_{index:04d}.S"
        path.write_text("\n".join(trace(rng, index)) + "\n", encoding="utf-8")
        paths.append(path)
    return paths
