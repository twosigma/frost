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

"""Make input panels and scalar reference answers for vec_matrix_bench."""

import os
import random
import struct
import sys
from collections.abc import Iterator
from typing import NamedTuple

PADDING_KIB = int(os.environ.get("FROST_MATRIX_PAD_KIB", "4"))


class Layout(NamedTuple):
    """Describe one kernel and the rows and columns grouped in each panel."""

    kernel: str
    bits: int
    rows: int
    cols: int = 8
    paired: bool = False


def layouts(vlen: int, m: int) -> Iterator[Layout]:
    """Select schedules for this vector length and product height."""
    if os.environ.get("FROST_MATRIX_COMPARE") == "rvv":
        # Preserve the placement sweep as a separate, byte-stable program.
        # The comparison uses the same scalar reference, height, K and timer.
        for groups in (1, 2, 4, 8):
            height = groups * vlen // 32
            if height > m:
                continue
            yield Layout(f"nib{groups}", 4, height)
            for kernel in ("word", "widen"):
                yield Layout(f"{kernel}{groups}", 8, height)
        return
    for bits, suffix in ((4, "4"), (8, "8"), (16, "bf")):
        if m == 8:
            yield Layout("one" + suffix, bits, 8)
        else:
            lanes = vlen // 32
            yield Layout(
                "mm" + suffix, bits, lanes, lanes, paired=vlen == 256 or bits != 16
            )
    suffix = "1" if m == 8 else "2"
    height = 8 if m == 8 else vlen // 16
    yield Layout("q4x" + suffix, 4, height)
    yield Layout("vx" + suffix, 4, height)
    yield Layout("vx" + suffix, 8, height)
    if m == 8:
        yield Layout("vfh", 16, 8)
        yield Layout("bvv", 16, 8)
    else:
        yield Layout("vf2", 16, vlen // 8, 4)


def fp32(value: int) -> int:
    """Return the binary32 representation of a small integer."""
    return int.from_bytes(struct.pack("<f", value), "little")


def encode(samples: list[int], bits: int, unpack: bool) -> bytes:
    """Pack one K step from a row of A or a column of B."""
    if bits == 16:
        return b"".join(struct.pack("<H", fp32(i) >> 16) for i in samples)
    if bits == 8:
        return bytes(i & 255 for i in samples)
    # Dots consume the four low nibbles of a word together, then the high
    # ones. Matrix instructions consume consecutive nibbles.
    if unpack:
        samples = [
            i for pair in zip(samples[:4], samples[4:], strict=True) for i in pair
        ]
    return bytes(
        (lo & 15) | ((hi & 15) << 4)
        for lo, hi in zip(samples[::2], samples[1::2], strict=True)
    )


def pack(src: list[list[int]], layout: Layout, width: int, left: bool) -> bytes:
    """Arrange a panel in the order consumed by the assembly loop."""
    h = layout.rows if left else layout.cols
    step = 1 if layout.kernel.startswith(("vf", "bv", "word", "widen")) else 32 // width
    if layout.kernel.startswith("nib"):
        step = 2
    # Interleave the two A tiles one LMUL 4 group at a time. Both
    # accumulators use the same four-register B group.
    tiles = 2 if left and layout.paired else 1
    span = 4 * step if tiles == 2 else step
    out = bytearray()
    k = len(src[0])
    assert len(src) % (h * tiles) == 0 and k % span == 0
    for block in range(0, len(src), h * tiles):
        for base in range(0, k, span):
            for tile in range(block, block + h * tiles, h):
                for pos in range(base, base + span, step):
                    group = [
                        encode(
                            row[pos : pos + step], width, layout.kernel.startswith("q4")
                        )
                        for row in src[tile : tile + h]
                    ]
                    if layout.kernel == "bvv":
                        group = group * 8 if left else [word * 8 for word in group]
                    out.extend(b"".join(group))
    return bytes(out)


def data(name: str, values: bytes) -> None:
    """Emit a page-aligned panel pair followed by space for speculative reads."""
    size = len(values) + 1024 * PADDING_KIB
    print(f"static const _Alignas(4096) uint8_t {name}[{size}] =")
    for j in range(0, len(values), 32):
        print('    "' + "".join(f"\\x{x:02x}" for x in values[j : j + 32]) + '"')
    print(";")


def emit(idx: int, layout: Layout, m: int, k: int, stream: bool) -> str:
    """Compute the scalar product before packing either input and emit one case."""
    name, bits, h, _, _ = layout
    # Small BF16 integers keep both reduction orders exact even at K=512.
    limit = 128 if bits == 8 else 8
    rng = random.Random(20261226)
    a = [[rng.randrange(-limit, limit) for _ in range(k)] for _ in range(m)]
    b = [[rng.randrange(-limit, limit) for _ in range(k)] for _ in range(8)]
    result = []
    for block in range(0, m, h):
        for col in b:
            for row in a[block : block + h]:
                dot = sum(x * y for x, y in zip(row, col, strict=True))
                result.append(fp32(dot) if bits == 16 else dot & 0xFFFFFFFF)

    width = 8 if name.startswith("vx") else bits
    left = pack(a, layout, width, True)
    right = pack(b, layout, width, False)
    stride = k * width // 8
    copies = 8 if name == "bvv" else 1
    assert len(left) == m * stride * copies
    assert len(right) == 8 * stride * copies
    print(f"extern kernel {name};")
    print(f"static const uint32_t answer{idx}[] = {{", *[f"{x}," for x in result], "};")
    data(f"hot{idx}", left + right)
    cold = "NULL"
    if stream:
        cold = f"stream{idx}"
        data(cold, left + right)
    control = stream and (bits, m, k) == (8, 32, 128)
    return (
        f'    {{"{name} {bits} {m} {k}", {name}, {m}, {stride}, {len(left)}, '
        f"{len(right)}, hot{idx}, {cold}, answer{idx}, {int(control)}}},"
    )


def main(vlen: int) -> None:
    """Write the C translation unit with both input copies and reference words."""
    assert vlen in (128, 256)
    if PADDING_KIB not in (4, 8, 12, 20):
        raise ValueError("FROST_MATRIX_PAD_KIB must be 4, 8, 12 or 20")
    print('#include "panels.h"')
    jobs = []
    shapes = [(32, 128)] if vlen == 128 else [(32, 128), (32, 512), (8, 128)]
    for m, k in shapes:
        for layout in layouts(vlen, m):
            stream = vlen == 256
            jobs.append(emit(len(jobs), layout, m, k, stream))
    print("const struct panel panels[] = {", *jobs, "    {0}", "};", sep="\n")


if __name__ == "__main__":
    main(int(sys.argv[1]))
