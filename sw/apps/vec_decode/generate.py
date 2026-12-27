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


"""Create three independently addressable heads with the same logical inputs."""

import math
import random
import struct


def emit(name: str, data: list[float], ctype: str = "float", stride: int = 48) -> None:
    """Put each head in a fresh page-aligned region with the requested padding."""
    print(f"static const {ctype} {name}[] DDR = {{")
    for i in range(0, len(data), 48):
        print(
            f"[{stride * (i // 48)}] = "
            + ",".join(x.hex() + "f" for x in data[i : i + 48])
            + ","
        )
    print("};")


def fp32(x: float) -> float:
    """Round the query to its stored precision."""
    return struct.unpack("<f", struct.pack("<f", x))[0]


def fp16(x: float) -> float:
    """Round a query or probability before the widening operation."""
    return struct.unpack("<e", struct.pack("<e", x))[0]


def main() -> None:
    """Use double arithmetic for the softmax and the two reference sums."""
    rng = random.Random(6307)
    print('#include "bench.h"')
    print('#define DDR __attribute__((aligned(4096),section(".ddr_rodata")))')
    q = [fp32(rng.randint(-137, 142) / 128.0 / 3) for _ in range(48)]
    # These inputs are exactly representable at both storage widths.
    k, v = [[rng.randint(-137, 142) / 128.0 for _ in range(128 * 48)] for _ in range(2)]
    emit("query", q)
    for mode in range(3):
        ctype = "float" if mode == 2 else "_Float16"
        emit(f"k{mode}", k, ctype, 288)
        emit(f"v{mode}", v, ctype, 288)
        x = list(map(fp16, q)) if mode == 1 else q
        scores = [sum(x[j] * k[i + j] for j in range(48)) for i in range(0, len(k), 48)]
        highest = max(scores)
        exp = [math.exp((s - highest) * 0.125) for s in scores]
        total = sum(exp)
        p = [a / total for a in exp]
        if mode == 1:
            p = list(map(fp16, p))
        ref = [sum(p[i] * v[i * 48 + j] for i in range(128)) for j in range(48)]
        emit(f"ref{mode}", ref)
    print("const struct head_case inputs[3] = {")
    for mode in range(3):
        print(f"{{k{mode}, v{mode}, query, ref{mode}}},")
    print("};")
    print(
        'static float work[128 + 48] __attribute__((section(".ddr_bss"),aligned(4096)));'
    )
    print("float *const workspace = work;")


if __name__ == "__main__":
    main()
