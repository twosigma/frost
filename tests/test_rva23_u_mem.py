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

"""Guard the signed split, raw ledger, atomic encodings and DMA boundaries."""

import struct
from pathlib import Path

import pytest
from test_rva23_u_state import check_selection, linked
from cocotb_tests import rva23_u_mem as mem
from cocotb_tests.rva23_plan import inputs


def test_memory(tmp_path: Path) -> None:
    """The architectural count excludes thirteen assist redirects."""
    check_selection(mem)
    rows = inputs(2)
    assert sum(len(r[4]) for r in rows) == 117
    assert sum(len(r[5]) for r in rows) == 104
    assert [r[4] for r in rows[7:10]] == [[4, 4, 9], [6, 6, 9], [6, 15, 9]]
    assert mem.memory(200, 1)[0][0] == 0xFFFFFFFF9BFEE1C4
    assert mem.memory(200, 4)[0][0] >> 32 == 0xFFFFFFFF
    assert mem.memory(203, 6)[0][1] != mem.memory(203, 7)[0][1]
    assert mem.memory(203, 6)[1] == mem.memory(203, 7)[1]
    assert mem.memory(204, 3)[1][:8] != mem.memory(204, 3)[1][64:72]
    linked(mem, tmp_path)


@pytest.mark.parametrize("p", range(18))
def test_atomic(p: int) -> None:
    """Bind W high bytes, signed old rd and both ordering bits."""
    site = "site_" + mem.AMO[p // 2] + "wd"[p % 2]
    word = mem.WORDS[site]
    assert word >> 26 & 1 == p & 1 and word >> 25 & 1 == p >> 1 & 1
    values, block = mem.memory(201, p)
    if not p & 1:
        assert values[0] == 0xFFFFFFFF80000002
        assert struct.unpack_from("<I", block, 68) == (0xDEADBEEF,)
        assert values[1] < 2**32
