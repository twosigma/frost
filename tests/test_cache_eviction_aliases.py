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

"""The software eviction helper preserves real coherent L2 collisions."""

import importlib
from pathlib import Path
import random
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "verif") not in sys.path:
    sys.path.insert(0, str(ROOT / "verif"))
model = importlib.import_module("cocotb_tests.cache.l2_index")


@pytest.mark.parametrize("cache_bytes", [4096, 32768, 2 * 1024**2, 4 * 1024**2])
@pytest.mark.parametrize("capacity_define", ["CACHE_L2_BYTES", "FROST_L2_CACHE_BYTES"])
def test_software_alias_keeps_hashed_set(
    tmp_path: Path, cache_bytes: int, capacity_define: str
) -> None:
    """Run the C helper and check its set, physical tag and byte offset."""
    source = tmp_path / "aliases.c"
    source.write_text(
        '#include <inttypes.h>\n#include <stdio.h>\n#include "cache_evict.h"\n'
        "int main(void) { uintptr_t a, b;\n"
        'while (scanf("%" SCNxPTR " %" SCNxPTR, &a, &b) == 2)\n'
        'printf("%" PRIxPTR " %" PRIxPTR "\\n", '
        "cache_l2_alias(a, b), frost_l2_collision_addr(a, b));\nreturn 0; }\n"
    )
    binary = tmp_path / "aliases"
    subprocess.run(
        [
            "gcc",
            "-std=gnu11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-D{capacity_define}={cache_bytes}u",
            "-I",
            str(ROOT / "sw/lib/include"),
            str(source),
            "-o",
            str(binary),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    way_bytes = cache_bytes // 4
    rng = random.Random(109)
    addresses = [0x80000000, 0x80600000, 0x81000018, 0x82000000, 0x83000000]
    addresses += [rng.randrange(0x80000000, 0x83000000) for _ in range(128)]
    pairs = [
        (address, address + step * way_bytes)
        for address in addresses
        for step in range(1, 16)
    ]
    result = subprocess.run(
        [str(binary)],
        input="".join(f"{a:x} {b:x}\n" for a, b in pairs),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    aliases = []
    for line in result.stdout.splitlines():
        alias, collision = [int(value, 16) for value in line.split()]
        assert alias == collision
        aliases.append(collision)
    assert len(aliases) == len(pairs)
    changed_index = False
    for (address, candidate), alias in zip(pairs, aliases, strict=True):
        assert alias == model.l2_alias(address, candidate, cache_bytes)
        assert model.l2_set(alias, cache_bytes) == model.l2_set(address, cache_bytes)
        assert alias // way_bytes == candidate // way_bytes
        assert alias // way_bytes != address // way_bytes
        assert alias % 64 == candidate % 64
        changed_index |= alias != candidate
    assert changed_index
