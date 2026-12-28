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

"""Static checks of the reference inputs to the vector and scalar area proofs."""

import hashlib
from math import isqrt
from pathlib import Path
import re

from fp_area_mutations import MUTATIONS

ROOT = Path(__file__).resolve().parents[1]
FORMAL = ROOT / "formal"
VECTOR = ROOT / "hw/rtl/cpu_and_mem/cpu/vector"

# SHA256 over the pre-area-reduction reference originals with whitespace
# stripped (including the same-source packed-mask fix in gold_vec_int_exec.sv,
# the unsigned byte-index fixes in gold_vec_int_exec.sv and gold_vec_engine.sv,
# the four-stage crypto core pipeline sync in gold_vec_crypto_exec.sv and
# gold_vec_ghash_group.sv, the widened non-split crypto bypass, the stage-3
# AES/GHASH/Zvbc S=4 bypass + stage-4 SHA-2 S=5 bypass + dual-128b AES,
# SHA-256 & GHASH + VLEN=128 split SHA-512 streaming, and 2/4-wide carry-less
# multiply in gold_vec_crypto_exec.sv).
# CI can check these even in a shallow checkout.
ORIGINALS = {
    "fp_div_unit": "f5572a9f347d0ad50ff9d13c3d3e83d0719d284816e14b00d9c036cb3b0f3fe5",
    "fp_engine": "17b88ee2c6c457a6d49cb4bc481b04cce97e4a4a2c8f88f196c415930d5df7b0",
    "fp_fma_pipe": "db1e489e8d4b9399cca180ff7a7b19f23b6e186201cc78efb213ac559cca6a19",
    "fp_shim": "d763cbea27f403ea3df49d6a20a4b5e68961b88d996ccbba69d43f1f14dd1cc6",
    "vec_aes_group": "9696c4582f8b447e413d6df19cf47916c91cea81ac9af08a635e2238927f4522",
    "vec_clmul_lane": "206ce1a012379b6b2edae95b57ee1880d34acddae98ede33bdb5e09b30da5efc",
    "vec_crypto_exec": "0bf9d775024b9fc1a48f6fce497461444e07fd47e2ec9af5f0817c9449933eac",
    "vec_engine": "15aa4116b1920364a3c29410eb105dd095cb8c4aeb73b21279d0b73454d8c804",
    "vec_fd_fma": "ff0436ea8eaee3c078f07e0271c893bc83bd660597877a2da820324905be8e11",
    "vec_fp_exec": "fc5253e4eb087099adee9eb6c8a9f3a2e26a7fd5b718817cda40b3276ff57f5d",
    "vec_fp_lane": "e903fd44b2491cd1100138960477bf4ce5ba2da9064560b035082f58263ed8a4",
    "vec_ghash_group": "4f340b5a27858aea91114da0f4f07b0c02d8dd39373588a6020250c053d57e62",
    "vec_int_exec": "891a2f22705c97e2f6ab4936b16a1c404e3654b98ed08915e64e215ccb38ac2c",
    "vec_int_lane": "2e6bd624c5ffec73d20a1e301adb179def9588c52dde9d5f52c1db16cc22a7e0",
    "vec_ordered_add": "fc1019f460b1a119c4daf9b49e852522a3fc972fe850a2a2e3088c84023c477b",
    "vec_ordered_sum": "0138012f5b87b251b9b02e3adef4de3feefb07e71483f55415c5f03316e97c2c",
}


def test_area_reference_closure() -> None:
    """Require a separate baseline, including each changed descendant."""
    names = "|".join(ORIGINALS)
    for name, expected in ORIGINALS.items():
        text = (FORMAL / f"gold_{name}.sv").read_text()
        code = re.sub(r'//[^\n]*|/\*.*?\*/|"[^"]*"', "", text, flags=re.S)
        assert re.search(rf"\bmodule\s+gold_{name}\b", code), name
        assert not re.search(rf"\b(?:{names})\b", code), name
        original = re.sub(rf"\bgold_(?=(?:{names})\b)", "", text)
        normalized = re.sub(r"\s+", "", original).encode()
        assert hashlib.sha256(normalized).hexdigest() == expected, name


def test_estimate_midpoints() -> None:
    """Derive all seven bits by rounding exact midpoint values to nearest."""
    oracle = (FORMAL / "fp_leaf_ieee_equiv_formal.sv").read_text()
    for table, name in (("vfrec7", "Rec"), ("vfrsqrt7", "Rsq")):
        expected = {}
        for i in range(128):
            # First compute twice the estimate, truncated, then round.
            if table == "vfrec7":
                twice = (2 * 256 * 256) // (257 + 2 * i)
            else:
                scale = 64 if i < 64 else 128
                twice = isqrt((4 * 256 * 256 * scale) // (129 + 2 * (i % 64)))
            expected[i] = (twice + 1) // 2 - 128
        body = oracle.split(f"{name} = {{", 1)[1].split("};", 1)[0]
        packed = int("".join(re.findall(r"224'h([0-9a-f]+)", body)), 16)
        assert packed == sum(value << (7 * i) for i, value in expected.items())
        for file in ("vec_fp_estimate.sv", "vec_fp_estimate_multi.sv"):
            entries = re.findall(
                rf"7'd(\d+):\s+{table}_table\s*=\s*7'd(\d+);",
                (VECTOR / file).read_text(),
            )
            assert len(entries) == 128
            assert {int(i): int(value) for i, value in entries} == expected


def test_negative_control_inputs() -> None:
    """Check staged edits and property names without running any proofs."""
    assert len({m.name for m in MUTATIONS}) == len(MUTATIONS)
    for mutation in MUTATIONS:
        mutation.inputs()
