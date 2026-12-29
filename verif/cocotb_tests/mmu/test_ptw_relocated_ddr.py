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

"""Compare Sv39 mappings of the first page of DDR at 0x80001000."""

from typing import Any

import cocotb
from cocotb_tests.mmu.test_ptw_walk_cache import (
    A,
    DFAULT_ACCESS,
    DFAULT_NONE,
    PBMT_IO,
    PBMT_NC,
    R,
    ROOT,
    V,
    Bench,
    pte,
    table,
)


@cocotb.test()
@cocotb.parametrize(pbmt=(PBMT_NC, PBMT_IO), level=(1, 2))
async def first_ddr_page_without_alias(dut: Any, pbmt: int, level: int) -> None:
    """VA 0x1000 translates to DDR at 0x80001000 for both page sizes."""
    b = Bench(dut, seed=1)
    b.pbmte = 1
    await b.reset()
    b.mem.write(ROOT, pte(table(0) >> 12, V))
    b.mem.write(table(0), pte(table(1) >> 12, V))
    b.mem.write(table(1) + 8, pte(0x80001, V | R | A, pbmt))
    expected_perms = 0b100000  # V | R | A sets only perm_r.
    small = await b.walk(1)
    assert (small["fault"], small["pbmt"], small["ppn"], small["perms"]) == (
        DFAULT_ACCESS,
        pbmt,
        0x80001,
        expected_perms,
    )

    await b.discard()
    b.mem.write(ROOT if level == 2 else table(0), pte(0x80000, V | R | A, pbmt))
    large = await b.walk(1)
    dut._log.info("4 KiB %s, superpage %s", small, large)
    assert (large["vpn"], large["level"], large["pbmt"]) == (1, level, pbmt)
    assert (large["fault"], large["ppn"], large["perms"]) == (
        DFAULT_ACCESS,
        0x80000,
        expected_perms,
    )

    # A walk starting just below DDR must not install that same superpage.
    below = await b.walk(0)
    assert below["fault"] == DFAULT_ACCESS and below["pbmt"] == pbmt

    # Ordinary PMA mappings can use per-page checks. A disjoint NC/IO
    # superpage also remains valid.
    for ppn, kind in ((0x80000, 0), (0x40000, pbmt)):
        await b.discard()
        b.mem.write(ROOT if level == 2 else table(0), pte(ppn, V | R | A, kind))
        allowed = await b.walk(1)
        assert (
            allowed["fault"],
            allowed["ppn"],
            allowed["pbmt"],
            allowed["perms"],
        ) == (
            DFAULT_NONE,
            ppn,
            kind,
            expected_perms,
        )
