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
    0x1E: 0x1E,  # G, SL, LG and LM
    0x10040: 0x10040,  # ASR and a software-defined permission
    0x20010: 0x30010,  # X, G and the implied loss of ASR
    0x40001: 0x4002F,  # without R and W, lose C and all three dependents
    0x3C0: 0x3C0,  # all four software-defined permissions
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
        low = n & 0xFFF
        assert low < 2048 and 0 <= n < 1 << 31
        src = 0
        if n >> 12:
            emit((n - low) | tmp << 7 | 0x37, f"lui x{tmp}, {n >> 12}", n - low)
            src = tmp
        if low or not src:
            emit(
                low << 20 | src << 15 | tmp << 7 | 0x13,
                f"addi x{tmp}, x{src}, {low}",
                n,
            )

    def shifted(n: int, shift: int) -> int:
        load(n)
        word = shift << 20 | tmp << 15 | 1 << 12 | tmp << 7 | 0x13
        emit(word, f"slli x{tmp}, x{tmp}, {shift}", n << shift)
        return n << shift

    def op(
        name: str, fun: int, rd: int, rs1: int, rs2: int, expected: int | None = None
    ) -> None:
        word = fun << 25 | rs2 << 20 | rs1 << 15 | rd << 7 | 0x7B
        if name == "yseale":
            operands = f"x{rd}, x{rs2}"
        elif name in ("ymv", "yamask"):
            operands = f"x{rd}, x{rs1}"
        else:
            operands = f"x{rd}, x{rs1}, x{rs2}"
        emit(word, f"{name} {operands}", expected)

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
    read("ymoder", 6, cap, (perms >> 17) & 1)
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

    # Use an aligned high address and lengths whose alignment masks are
    # known without implementing compressed bounds. For a power 2^k, k >= 12,
    # the exponent is k - 12. Three more bits store that exponent.
    high = shifted(rng.randrange(8, 16), 60)
    op("yadd", 0x03, cap, root, tmp, high)
    op("ymv", 0x03, value, cap, 0, high)
    op("yeq", 0x06, result, cap, value, 1)
    offset = rng.randrange(1, 2048)
    for delta, address in ((-offset, high - offset), (offset, high)):
        word = (delta & 0xFFF) << 20 | value << 15 | 4 << 12 | value << 7 | 0x7B
        emit(word, f"yaddi x{value}, x{value}, {delta}", address)
    op("yeq", 0x06, result, cap, value, 1)
    # YBNDSWI encodes 4096 as zero and lengths 1..255 directly.
    size = rng.randrange(1, 256) if index % 2 else 4096
    word = (0xE00 | (size & 0xFF)) << 20 | cap << 15 | 5 << 12 | value << 7 | 0x7B
    emit(word, f"ybndswi x{value}, x{cap}, {size}", high)
    read("ytagr", 4, value, 1)
    read("ylenr", 3, value, size)
    op("yss", 0x0E, result, root, value, 1)
    op("yss", 0x0E, result, value, root, 0)
    op("yeq", 0x06, result, value, cap, 0)
    power = rng.randrange(13, 60)
    wide = shifted(1, power)
    alignment = 1 << (power - 9)
    op("yamask", 0x78, result, tmp, 0, (1 << 64) - alignment)
    op("ybndsw", 0x1B, value, cap, tmp, high)
    read("ytagr", 4, value, 1)
    read("ybaser", 0, value, high)
    read("ytopr", 2, value, high + wide)
    read("ylenr", 3, value, wide)
    emit(1 << 20 | tmp << 15 | tmp << 7 | 0x13, f"addi x{tmp}, x{tmp}, 1", wide + 1)
    op("ybndsw", 0x1B, value, cap, tmp)
    read("ytagr", 4, value, 0)
    op("ybndsrw", 0x23, value, cap, tmp)
    read("ytagr", 4, value, 1)
    read("ylenr", 3, value, wide + alignment)
    read("yhir", 7, value)

    # YMODEW changes a capability field without changing the executing mode.
    op("ymodew", 0x2B, value, root, 0)
    read("ymoder", 6, value, 0)
    read("ytagr", 4, value, 1)
    load(1)
    op("ymodew", 0x2B, value, value, tmp)
    op("yeq", 0x06, result, root, value, 1)
    op("yseale", 0x17, sealed, 0, root)
    op("ypermc", 0x13, value, sealed, 0)
    op("yeq", 0x06, result, sealed, value, 1)
    op("ypermc", 0x13, value, sealed, tmp)
    read("ytagr", 4, value, 0)
    op("ymodew", 0x2B, value, sealed, 0)
    read("ytagr", 4, value, 0)
    # A reserved bit in either metadata field survives a raw transfer but
    # prevents YBLD from deriving a tagged capability, even from the root.
    bit = rng.randrange(28, 43) if index % 2 else rng.randrange(53, 60)
    malformed = shifted(1, bit)
    op("yhiw", 0x01, value, cap, tmp, high)
    read("yhir", 7, value, malformed)
    read("ytagr", 4, value, 0)
    op("ybld", 0x0F, value, root, value)
    read("ytagr", 4, value, 0)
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
