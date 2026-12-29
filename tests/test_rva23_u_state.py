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

"""Independent selection, linked instruction and portable projection checks."""

import os
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest
import rva23_reference as ref
from cocotb_tests import rva23_common as wire, rva23_u_state as state
from cocotb_tests.rva23_order import app_inputs
from cocotb_tests.rva23_plan import PLANS, selection


def check_selection(suite: Any) -> None:
    """Exercise the exact byte envelope and independently mutated HTIF words."""
    name = suite.__name__.split(".")[-1]
    number, _, _, count, size, rows, htif, limit = PLANS[name]
    assert (number, count, size, rows, limit) == (
        suite.NUMBER,
        len(suite.LAYOUT),
        wire.total_bytes(suite.LAYOUT),
        len(suite.EXPECTED),
        suite.WATCHDOG,
    )
    inputs = selection(name)["ordered_inputs"]
    assert [(t.case, t.phase, t.size) for t in suite.LAYOUT] == [
        (r[0], r[1], r[6]) for r in inputs
    ]
    assert wire.select_suite(name, name, "0")
    for selector in (None, "rva23_u_exec", "unknown"):
        with pytest.raises(AssertionError):
            wire.select_suite(name, selector, "0")
    data = struct.pack(
        "<QQ", 32, (2 << 62) | sum(1 << (ord(c) - 65) for c in "IMAFDCV")
    )
    for key, b in suite.EXPECTED.items():
        data += struct.pack("<3I", *map(int, key.split("/")), len(b)) + b
    data += bytes(-len(data) % 16)
    assert len(data) == htif

    def decode(raw: bytes) -> dict[str, bytes]:
        return ref.portable(
            "".join(f"{n:08x}\n" for (n,) in struct.iter_unpack("<I", raw)), suite
        )

    assert decode(data) == suite.EXPECTED
    for i in (0, 8, 15, 16, 24, 28, len(data) - 1):
        bad = bytearray(data)
        bad[i] ^= 128 if i == 15 else 1
        with pytest.raises(AssertionError):
            decode(bytes(bad))
    for bad_data in (data[:-4], data + bytes(4)):
        with pytest.raises(AssertionError):
            decode(bad_data)


def linked(suite: Any, tmp_path: Path, *, slice_id: int = 0) -> None:
    """Audit both linked layouts of the selected slice with the pinned compiler."""
    if not shutil.which("riscv64-linux-gcc") and not os.environ.get("CI"):
        pytest.skip("requires the pinned cross compiler")
    name = getattr(suite, "APP", suite.__name__.split(".")[-1])
    for folder in ("common", "lib"):
        (tmp_path / folder).symlink_to(ref.ROOT / "sw" / folder)
    for key in wire.SUITES:
        shutil.copytree(
            ref.ROOT / "sw/apps" / key,
            tmp_path / "apps" / key,
            ignore=shutil.ignore_patterns("sw.*", "build", "*.mem", ".frost*"),
        )
    app = tmp_path / "apps" / name
    for tier in ("bram", "ddr"):
        subprocess.run(
            [
                "make",
                "-s",
                "sw.elf",
                f"MEM_CONFIG={tier}",
                f"FROST_RVA23_SLICE={slice_id}",
            ],
            cwd=app,
            check=True,
            timeout=30,
        )
        image = wire.Image(app / "sw.elf")
        image.check_map(suite.NUMBER, slice_id)
        suite.audit(image)
        with pytest.raises(AssertionError):
            image.check_map(suite.NUMBER, slice_id ^ 1)
        image.pc["rva23_suite"] = 0
        with pytest.raises(AssertionError):
            image.check_map(suite.NUMBER, slice_id)


def test_shared_inputs_exclude_tier_outputs(tmp_path: Path) -> None:
    """Building the other tier changes sw.S while probes.S remains an input."""
    sources = {
        tmp_path / name for name in ("Makefile", "probes.S", "ops.inc", "main.c")
    }
    for p in sources:
        p.touch()
    assert app_inputs(tmp_path) == sources
    for name in ("sw.S", "sw.elf", "sw.mem", "sw64.mem", "sw_ddr.mem"):
        (tmp_path / name).touch()
    assert app_inputs(tmp_path) == sources


def test_state(tmp_path: Path) -> None:
    """Check all context records and both enable twins."""
    check_selection(state)
    assert all(len(state.owner_bytes(j)) == 1328 for j in range(3))
    assert (
        state.POINTERS[3] == state.POINTERS[4]
        and state.FAULTS[3]
        and not state.FAULTS[4]
    )
    linked(state, tmp_path)
