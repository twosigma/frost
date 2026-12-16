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

"""Check the advertised vector length and crypto results from one BRAM image."""

from .test_vec_aes_group import model as aes
from .test_vec_clmul_lane import clmul
from .test_vec_ghash_group import zvkg
from .test_vec_sha2_group import model as sha, pack

MASK = (1 << 64) - 1
SEWS = (8, 16, 32, 64)
MINIMA = (32, 64, 128, 256)
SHA_FORMS = ("MS", "CH", "CL")
# Functional witnesses only. Zvkt timing qualification is separate.
ZVKN = {"AES", "ANDN", "ROR"} | {
    f"SHA{bits}-{op}" for bits in (256, 512) for op in SHA_FORMS
}
WITNESSES = {
    "Zvkn": ZVKN,
    "Zvknc": ZVKN | {"CLMUL", "CLMULH"},
    "Zvkng": ZVKN | {"GHASH", "GMUL"},
}
RECORDS = 16
SIGNATURE_WORDS = 2 * (8 + 4 * RECORDS)  # BRAM reader returns 32-bit words.


def check_minimum(bits: int, vlenb: int, capacities: list[int]) -> None:
    """Check the byte and LMUL=1 element lower bounds independently."""
    assert 8 * vlenb >= bits, f"Zvl{bits}b: vlenb={vlenb}"
    for sew, vl in zip(SEWS, capacities, strict=True):
        if sew <= bits:
            assert vl >= bits // sew, f"Zvl{bits}b: e{sew} VLMAX={vl}"


def operands() -> tuple[list[int], list[int], list[int]]:
    """Reconstruct three two-group inputs from vec_test.h's xorshift64* seed."""
    x = 0x9E3779B97F4A7C15
    data = []
    # main.c fills three 16-word images. The restart consumes two groups.
    for _ in range(3 * 16):
        x ^= (x << 13) & MASK
        x ^= x >> 7
        x ^= (x << 17) & MASK
        data.append((x * 0x2545F4914F6CDD1D) & MASK)
    return data[:8], data[16:24], data[32:40]


def expected_results() -> dict[str, int]:
    """Return the 256-bit images in arch.h order, including preserved tails."""
    d, a, b = operands()
    state, key, block = (pack(group[:2], 64) for group in (d, a, b))
    tail = pack(d[2:4], 64) << 128
    results = {"AES": tail | aes("EM", 0, state, key)}
    lanes = [
        [(value >> shift) & 0xFFFFFFFF for shift in range(0, 128, 32)]
        for value in (state, key, block)
    ]
    for op in SHA_FORMS:
        results[f"SHA256-{op}"] = tail | pack(sha(op, 32, *lanes), 32)
    pairs = list(zip(a[:4], b[:4], strict=True))
    results["ANDN"] = pack([x & ~y for x, y in pairs], 64)
    results["ROR"] = pack(
        [((x >> (n & 63)) | (x << (-n & 63))) & MASK for x, n in pairs], 64
    )
    products = [clmul(x, y) for x, y in pairs]
    results["CLMUL"] = pack([p & MASK for p in products], 64)
    results["CLMULH"] = pack([p >> 64 for p in products], 64)
    results["GHASH"] = tail | zvkg(state, key, block, False)
    results["GMUL"] = tail | zvkg(state, key, 0, True)
    for op in SHA_FORMS:
        results[f"restart-{op}"] = pack(sha(op, 64, d[4:], a[4:], b[4:]), 64)
    for op in SHA_FORMS:
        results[f"SHA512-{op}"] = pack(sha(op, 64, d[:4], a[:4], b[:4]), 64)
    return results


def verify(words: list[int], vlen: int) -> str:
    """Require every witness in this run, including the IRQ reference images."""
    assert vlen in (128, 256) and len(words) == SIGNATURE_WORDS
    data = [lo | hi << 32 for lo, hi in zip(words[::2], words[1::2], strict=True)]
    misa, vlenb, *capacities = data[:6]
    traps, bodies = data[6:8]
    assert misa & (1 << 21), "misa.V missing"
    for bits in MINIMA:
        if bits <= vlen:
            check_minimum(bits, vlenb, capacities)
    assert vlenb * 8 == vlen, f"wrong VLEN: vlenb={vlenb}"
    assert capacities == [vlen // sew for sew in SEWS], f"wrong VLMAX: {capacities}"
    assert traps == (15 if vlen == 128 else 12), f"wrong SHA trap count: {traps}"
    expected = expected_results()
    assert bodies == len(expected) == RECORDS, f"wrong result count: {bodies}"
    checked = set()
    for index, (name, want) in enumerate(expected.items()):
        start = 8 + 4 * index
        got = pack(data[start : start + 4], 64)
        assert got == want, f"{name}: got {got:064x}, expected {want:064x}"
        checked.add(name)
    for extension, needed in WITNESSES.items():
        assert needed <= checked, f"{extension} missing {needed - checked}"
    return (
        f"misa.V=1 vlenb={vlenb} VLMAX={capacities} traps={traps} "
        f"checked {bodies} results: {', '.join(expected)}"
    )
