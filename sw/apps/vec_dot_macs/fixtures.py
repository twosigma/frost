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

"""Emit cached inputs and scalar answers without reading weights at startup."""

import random
import struct

ROWS = 32
BLOCK = 32
Block = tuple[int, list[int]]
Matrix = list[list[Block]]


def matrix(rng: random.Random, rows: int, blocks: int, bits: int) -> Matrix:
    """Draw signed samples and nonzero binary16 scales in eighths."""
    lo, hi = (-8, 7) if bits == 4 else (-128, 127)
    return [
        [
            (
                rng.choice((-3, -2, -1, 1, 2, 3)),
                [rng.randint(lo, hi) for _ in range(BLOCK)],
            )
            for _ in range(blocks)
        ]
        for _ in range(rows)
    ]


def reference(row: list[Block], activation: list[Block]) -> int:
    """Compute the expected FP32 word from the unpacked signed samples."""
    total = 0
    for (dw, w), (dx, x) in zip(row, activation, strict=True):
        dot = sum(a * b for a, b in zip(w, x, strict=True))
        total += dw * dx * dot
        # Every intermediate sum, including either Q4 association, is exact.
        assert abs(total) < 2**24
    return struct.unpack("<I", struct.pack("<f", total / 64))[0]


def scale(block: Block) -> bytes:
    """Encode one scale little-endian."""
    return struct.pack("<e", block[0] / 8)


def payload(block: Block, layout: str) -> bytes:
    """Encode a group of 32 weights before interleaving rows."""
    values = block[1]
    if layout == "q8":
        return bytes(x & 255 for x in values)
    # Raw blocks bias both nibbles, 16x1 uses two signed nibbles and the
    # four-byte panel biases just the low nibble.
    low = 0 if layout == "16x1" else 8
    high = 8 if layout == "raw" else 0
    return bytes(
        ((a + low) & 15) | (((b + high) & 15) << 4)
        for a, b in zip(values[:16], values[16:], strict=True)
    )


def pack(rows: Matrix, bits: int, layout: str, height: int) -> bytes:
    """Interleave one byte or one word per row within each tile."""
    out = bytearray()
    step = 4 if layout == "panel" else 1
    for start in range(0, len(rows), height):
        scales = bytearray()
        for block in zip(*rows[start : start + height], strict=True):
            (scales if layout == "panel" else out).extend(b"".join(map(scale, block)))
            data = [payload(b, layout if bits == 4 else "q8") for b in block]
            for i in range(0, len(data[0]), step):
                for d in data:
                    out.extend(d[i : i + step])
        out.extend(scales)
    assert len(out) == len(rows) * len(rows[0]) * (4 * bits + 2)
    return bytes(out)


def emit(name: str, data: bytes) -> None:
    """Place a page-aligned array in the DDR image."""
    # A guard page keeps a sequential prefetch from reaching the next array.
    print(f"static const uint8_t {name}[{len(data) + 4096}] DDR = {{")
    for i in range(0, len(data), 32):
        print(",".join(map(str, data[i : i + 32])) + ",")
    print("};")


def main() -> None:
    """Emit a single C translation unit for both vector widths."""
    print('#include "kernels.h"')
    print('#define DDR __attribute__((section(".ddr_rodata"), aligned(4096)))')
    cases = []
    rng = random.Random(7821)
    for k in (288, 768):
        x = matrix(rng, 4, k // BLOCK, 8)
        # Exercise two adjacent (-128) * (-128) products in a packed dot.
        x[0][0][1][:2] = [-128, -128]
        emit(f"x{k}", pack(x[:1], 8, "raw", 1))
        for n in (1, 4):
            emit(f"x{k}_{n}", pack(x[:n], 8, "panel", n))
        for bits in (4, 8):
            w = matrix(rng, ROWS, k // BLOCK, bits)
            if bits == 8:
                w[0][0][1][:2] = [-128, -128]
            ref = [reference(row, a) for a in x for row in w]
            print(
                f"static const uint32_t ref{k}_{bits}[] = {{",
                ",".join(map(str, ref)),
                "};",
            )
            kernels = [
                ("direct", f"direct{bits}", "raw", 1, 1, 0),
                ("repack", f"ggml_gemv_q{bits}_0_16x1_q8_0", "16x1", 16, 1, 0),
                ("mv", "dot4_split" if bits == 4 else "mv8_256", "panel", 32, 1, 256),
                ("mv", f"mv{bits}_512", "panel", 32, 1, 512),
                ("mm", f"mm{bits}", "panel", 16, 4, 256),
                ("mm", f"mm{bits}", "panel", 32, 4, 512),
            ]
            if bits == 4:
                kernels.append(("serial", "dot4_32", "panel", 32, 1, 256))
            for name, fn, layout, height, n, vlen in kernels:
                buf = f"w{len(cases)}"
                data = pack(w, bits, layout, height)
                emit(buf, data)
                emit(buf + "h", data)
                a = f"x{k}"
                if layout == "panel" and not fn.startswith("dot4_"):
                    a += f"_{n}"
                cases.append(
                    f'{{"{name}", {bits}, {k}, {n}, {vlen}, {fn}, {buf}, {buf}h, {a}, ref{k}_{bits}}}'
                )
    print("const struct fixture cases[] = {", ",\n".join(cases), "};")
    print("const unsigned case_count = sizeof cases / sizeof *cases;")


if __name__ == "__main__":
    main()
