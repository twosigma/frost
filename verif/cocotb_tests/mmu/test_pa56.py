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

"""Sv39 with a 1 GiB DDR window ending exactly at 2**56.

The last page is the last one software can use: with RVY's tag table, which
takes the top of the window, the page below the table.
"""

from typing import Any

import cocotb
from cocotb_tests.if_stage import test_immu as fetch
from cocotb_tests.mmu import dmmu_driver as data
from cocotb_tests.mmu import test_ptw_walk_cache as ptw
from config import RVY_TAG_TABLE_BYTES


LAST_PPN = (1 << 44) - 1 - (RVY_TAG_TABLE_BYTES >> 12)
LAST_PAGE = LAST_PPN << 12


@cocotb.test()
async def ptw_last_page(dut: Any) -> None:
    """Keep all pointer bits on a cache hit and refuse NC/IO without an alias."""
    assert len(dut.o_line_req_addr) == 56
    b = ptw.Bench(dut, seed=1)
    b.pbmte = 1
    await b.reset()
    root = LAST_PPN - 3
    dut.i_root_ppn.value = root
    b.mem.write(root << 12, ptw.pte(root + 1, ptw.V))
    b.mem.write((root + 1) << 12, ptw.pte(root + 2, ptw.V))
    for vpn, pbmt in enumerate((0, ptw.PBMT_NC, ptw.PBMT_IO)):
        b.mem.write(
            ((root + 2) << 12) + vpn * 8,
            ptw.pte(LAST_PPN, ptw.V | ptw.R | ptw.A, pbmt),
        )
        got = await b.walk(vpn)
        assert got["ppn"] == LAST_PPN and got["pbmt"] == pbmt
        assert got["fault"] == (ptw.DFAULT_ACCESS if pbmt else ptw.DFAULT_NONE)
        assert b.reads == 3 + vpn


@cocotb.test()
async def dmmu_last_page(dut: Any) -> None:
    """Check the highest physical page on a walk and a subsequent DTLB hit."""
    await data._setup(dut)
    op = data.Op()
    leaf = data.Leaf(vpn=op.va >> 12, ppn=LAST_PPN)
    for cold in (True, False):
        data._issue(dut, op)
        await data._cycle(dut)
        dut.i_iss_valid.value = 0
        if cold:
            assert not int(dut.o_iss_out_valid.value)
            await data._install(dut, leaf)
        assert int(dut.o_iss_out_valid.value)
        assert int(dut.o_iss_out_fault.value) == data.NONE
        assert int(dut.o_iss_out_addr.value) == LAST_PAGE + (op.va & 0xFFF)
        await data._cycle(dut)


@cocotb.test()
async def immu_last_page(dut: Any) -> None:
    """Fetch directly from a walk response and then hit the same ITLB entry."""
    assert len(dut.o_pa0) == 56
    await fetch._setup(dut)
    pc = 0x4040
    await fetch._move_pc(dut, pc)
    dut.i_active.value = 1
    await fetch._cycle(dut)
    await fetch._accept_request(dut, pc >> 12)
    await fetch._return_leaf(dut, fetch.Leaf(vpn=pc >> 12, ppn=LAST_PPN))
    fetch._assert_window(dut, fetch.Window(LAST_PAGE + 0x40, LAST_PAGE + 0x44))
    await fetch._move_pc(dut, pc + 8)
    await fetch._cycle(dut)
    fetch._assert_window(dut, fetch.Window(LAST_PAGE + 0x48, LAST_PAGE + 0x4C))
