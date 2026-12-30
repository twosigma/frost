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

"""Generate matching weight copies and one, two or four packed inputs."""

import random
import struct

Block = tuple[int, list[int]]
Row = list[Block]


def make_row(rng: random.Random, k: int, limit: int) -> Row:
    """Include the extreme values and signed half scales with 11 significant bits."""
    row = [
        (
            rng.choice((-1, 1)) * rng.randrange(1024, 2048),
            [rng.randrange(-limit, limit) for _ in range(32)],
        )
        for _ in range(k // 32)
    ]
    row[0][1][:2] = [-limit, limit - 1]
    row[0][1][16:18] = [limit - 1, -limit]
    return row


def reference(w: Row, x: Row) -> tuple[int, int]:
    """Compute the FP32 word and inexact flag in block order."""
    # A scale is an exact multiple of 2^-10. Its product with another
    # scale fits in FP32. Keep an integer numerator over 2^20 so that the
    # multiply and add have just one rounding, including at ties.
    numerator = 0
    inexact = False
    for (dw, a), (dx, b) in zip(w, x, strict=True):
        dot = sum(i * j for i, j in zip(a, b, strict=True))
        exact = numerator + dw * dx * dot
        assert abs(exact) < 2**53
        rounded = struct.unpack("<f", struct.pack("<f", exact * 2.0**-20))[0]
        numerator = int(rounded * 2**20)
        inexact |= numerator != exact
    return struct.unpack("<I", struct.pack("<f", numerator * 2.0**-20))[0], int(inexact)


def scale(b: Block) -> bytes:
    """Encode the signed FP16 scale in little-endian order."""
    return struct.pack("<e", b[0] / 1024)


def words(b: Block) -> bytes:
    """Encode the signed activation bytes in column order."""
    return bytes(v & 255 for v in b[1])


def tile(rows: list[Row]) -> tuple[bytes, bytes]:
    """Pack the four word groups and scales of one 32-row tile."""
    payload = bytearray()
    scales = bytearray()
    for block in zip(*rows, strict=True):
        for first in range(0, 16, 4):
            for _, a in block:
                for j in range(first, first + 4):
                    payload.append((a[j] + 8) | ((a[j + 16] & 15) << 4))
        scales.extend(b"".join(map(scale, block)))
    return bytes(payload), bytes(scales)


def four(rows: list[Row]) -> bytes:
    """Interleave four inputs in groups of four consecutive samples."""
    data = bytearray()
    for block in zip(*rows, strict=True):
        data.extend(b"".join(map(scale, block)))
        for i in range(0, 32, 4):
            data.extend(b"".join(words(b)[i : i + 4] for b in block))
    return bytes(data)


def emit(label: str, data: bytes) -> None:
    """Emit one page-aligned array with padding after the data."""
    # Keep a gap between otherwise adjacent regions in the cold scan.
    print(f"static const uint8_t {label}[{len(data) + 4096}] DDR = {{")
    for i in range(0, len(data), 32):
        print(", ".join(map(str, data[i : i + 32])) + ",")
    print("};")


def main() -> None:
    """Write matched inputs, expected results and the guarded output buffer."""
    print('#include "cases.h"')
    print('#define DDR __attribute__((section(".ddr_rodata"), aligned(4096)))')
    cases = [(32, 32), (64, 64), (96, 96), (288, 1024), (768, 288)]
    rng = random.Random(73518)
    jobs = []
    groups = []
    pairs = []
    extra = random.Random(51953)
    for i, (k, nc) in enumerate(cases):
        x = make_row(rng, k, 128)
        weights = [make_row(rng, k, 8) for _ in range(nc)]
        answer = [reference(row, x) for row in weights]
        parts = [tile(weights[j : j + 32]) for j in range(0, nc, 32)]
        tiled = b"".join(w + s for w, s in parts)
        stream = b"".join(w for w, _ in parts) + b"".join(s for _, s in parts)
        assert len(tiled) == len(stream) == nc * k // 32 * 18
        emit(f"tiles{i}", tiled)
        emit(f"stream{i}", stream)
        emit(f"blocks{i}", b"".join(scale(b) + words(b) for b in x))
        emit(f"words{i}", b"".join(map(words, x)) + b"".join(map(scale, x)))
        expected = ",".join(str(a) for a, _ in answer)
        print(f"static const uint32_t ref{i}[] DDR = {{{expected}}};")
        flags = max(f for _, f in answer)
        jobs.append(
            f"{{{k},{nc},1,tiles{i},stream{i},blocks{i},words{i},ref{i},{flags}}}"
        )
        inputs = [x] + [make_row(extra, k, 128) for _ in range(3)]
        # The long single-input case uses a larger matrix. For two and
        # four inputs test the first 288 outputs of the same matrix.
        nc = min(nc, 288)
        tiled = tiled[: nc * k // 32 * 18]
        weights = weights[:nc]
        emit(f"interleaved{i}", four(inputs))
        emit(f"separate{i}", tiled)
        emit(f"grouped{i}", tiled)
        answers = [reference(row, a) for a in inputs for row in weights]
        expected = ",".join(str(a) for a, _ in answers)
        print(f"static const uint32_t grouped_ref{i}[] DDR = {{{expected}}};")
        flags = max(f for _, f in answers)
        groups.append(
            f"{{{k},{nc},4,separate{i},grouped{i},interleaved{i},"
            f"interleaved{i},grouped_ref{i},{flags}}}"
        )
        emit(f"twice{i}", tiled)
        emit(f"pair{i}", tiled)
        raw = b"".join(scale(b) + words(b) for a in inputs[:2] for b in a)
        emit(f"raw{i}", raw)
        flags = max(f for _, f in answers[: 2 * nc])
        pairs.append(
            f"{{{k},{nc},2,twice{i},pair{i},raw{i},raw{i},grouped_ref{i},{flags}}}"
        )
    jobs.extend(groups)
    jobs.extend(pairs)
    size = max(max(nc for _, nc in cases) + 32, 4 * (288 + 32))
    print(
        f'static uint32_t buffer[{size}] __attribute__((section(".ddr_bss"), aligned(64)));'
    )
    print("uint32_t *const result = buffer + 16;")
    print("const struct stream_case cases[] = {", ",\n".join(jobs), ", {0}};")


if __name__ == "__main__":
    main()
