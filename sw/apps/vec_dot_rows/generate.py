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

"""Build paired cases from one set of samples at each reduction length."""

import random

from fixtures import BLOCK, ROWS, Matrix, emit, matrix, pack, payload, reference, scale


def fold(rows: Matrix, bits: int, *, split_input: bool = False) -> bytes:
    """Keep one row's consecutive blocks together, followed by the scale array."""
    data = bytearray()
    scales = bytearray()
    for start in range(0, len(rows[0]), 8):
        for row in rows:
            group = row[start : start + 8]
            words = [payload(b, "panel" if bits == 4 else "q8") for b in group]
            if split_input:
                for offset in (0, 16):
                    for block in words:
                        data.extend(block[offset : offset + 16])
            else:
                for block in words:
                    data.extend(block)
            scales.extend(b"".join(map(scale, group)))
    return bytes(data + scales)


def main() -> None:
    """Use separate cold and warm copies for each kernel and height."""
    print('#include "rows.h"')
    print('#define DDR __attribute__((section(".ddr_rodata"), aligned(4096)))')
    jobs = []
    rng = random.Random(7241)
    for k in (288, 768):
        x = matrix(rng, 1, k // BLOCK, 8)
        x[0][0][1][:2] = [-128, -128]
        emit(f"x{k}", pack(x, 8, "panel", 1))
        emit(f"halves{k}", fold(x, 8, split_input=True))
        emit(f"raw{k}", pack(x, 8, "raw", 1))
        for bits in (4, 8):
            w = matrix(rng, ROWS, k // BLOCK, bits)
            if bits == 8:
                w[0][0][1][:2] = [-128, -128]
            # The grouped sum reorders FP additions. Bound every subset
            # of block products so the dyadic test remains bit-exact.
            for row in w[:4]:
                bound = 0
                for (dw, a), (dx, b) in zip(row, x[0], strict=True):
                    bound += abs(
                        dw * dx * sum(u * v for u, v in zip(a, b, strict=True))
                    )
                assert bound < 2**24
            ref = f"ref{k}_{bits}"
            print(f"static const uint32_t {ref}[] = {{")
            print(",".join(str(reference(row, x[0])) for row in w), "};")
            for r in (1, 2, 4, 8, ROWS):
                panels = pack(w[:r], bits, "panel", r)
                if r == ROWS:
                    narrow = "dot4_split" if bits == 4 else "mv8_256"
                    cases = [(narrow, panels, 256), (f"mv{bits}_512", panels, 512)]
                else:
                    samples = bytearray()
                    scales = bytearray()
                    for block in zip(*w[:r], strict=True):
                        data = [
                            payload(b, "panel" if bits == 4 else "q8") for b in block
                        ]
                        for column in zip(*data, strict=True):
                            samples.extend(column)
                        scales.extend(b"".join(map(scale, block)))
                    assert len(samples + scales) == len(panels)
                    cases = [
                        (f"wide{bits}", samples + scales, 0),
                        (f"rows{bits}", panels, 0),
                    ]
                    if r <= 4:
                        cases.append((f"fold{bits}", fold(w[:r], bits), 0))
                for fn, buf, vlen in cases:
                    tag = f"w{len(jobs)}"
                    emit(tag, buf)
                    emit(tag + "h", buf)
                    activation = {"dot4_split": "raw", "fold4": "halves"}.get(fn, "x")
                    jobs.append(
                        f'{{"{fn}", {bits}, {k}, {r}, {vlen}, {fn}, {tag}, {tag}h, {activation}{k}, {ref}}}'
                    )
    print("const struct row_case jobs[] = {", ",\n".join(jobs), "};")
    print("const unsigned count = sizeof jobs / sizeof *jobs;")


if __name__ == "__main__":
    main()
