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

"""Check the FIX demo's millisecond fields and approximate calendar."""

import ctypes
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which("gcc"), reason="needs a host C compiler")
def test_fix_timestamp(tmp_path: Path) -> None:
    """Compare an exact millisecond field and its malformed neighbors."""
    lib = Path(__file__).resolve().parents[1] / "sw/lib"
    obj = tmp_path / "fix.so"
    subprocess.run(
        [
            "gcc",
            "-O2",
            "-fPIC",
            "-shared",
            "-I",
            lib / "include",
            lib / "src/fix.c",
            "-o",
            obj,
        ],
        check=True,
        timeout=15,
    )
    parse = ctypes.CDLL(str(obj)).parse_timestamp
    parse.argtypes = [ctypes.c_char_p]
    parse.restype = ctypes.c_uint64

    field = b"19700101-00:00:00.001"
    assert parse(field) == 1_000_000
    for i in range(len(field)):
        assert parse(field[:i]) == 0
        assert parse(field[:i] + b"X" + field[i + 1 :]) == 0
    for suffix in (b"X", b"0", b" ", b"\n", b".123"):
        assert parse(field + suffix) == 0

    # FROST counts 30 days per month and 365 days per year. Day 31 is legal.
    assert parse(b"19700231-00:00:00.000") == 60 * 86_400 * 10**9
    assert parse(b"19710101-00:00:00.000") == 365 * 86_400 * 10**9
    last_ms = (2**64 - 1) // 1_000_000
    assert parse(b"25541214-23:34:33.709") == last_ms * 1_000_000
    assert parse(b"25541214-23:34:33.710") == 0
