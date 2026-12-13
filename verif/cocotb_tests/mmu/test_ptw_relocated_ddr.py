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


class SuperpageAcceptedError(AssertionError):
    """A superpage returns a clean translation for a refused DDR page."""


# The walker tests the base PPN before the superpage takes low bits from the VPN.
@cocotb.test(expect_error=SuperpageAcceptedError)
@cocotb.parametrize(pbmt=(PBMT_NC, PBMT_IO), level=(1, 2))
async def first_ddr_page_without_alias(dut: Any, pbmt: int, level: int) -> None:
    """VA 0x1000 translates to DDR at 0x80001000 for both page sizes."""
    b = Bench(dut, seed=1)
    b.pbmte = 1
    await b.reset()
    b.mem.write(ROOT, pte(table(0) >> 12, V))
    b.mem.write(table(0), pte(table(1) >> 12, V))
    b.mem.write(table(1) + 8, pte(0x80001, V | R | A, pbmt))
    small = await b.walk(1)
    assert (small["fault"], small["pbmt"], small["ppn"]) == (
        DFAULT_ACCESS,
        pbmt,
        0x80001,
    )

    await b.discard()
    b.mem.write(ROOT if level == 2 else table(0), pte(0x80000, V | R | A, pbmt))
    large = await b.walk(1)
    dut._log.info("4 KiB %s, superpage %s", small, large)
    assert (large["vpn"], large["level"], large["pbmt"]) == (1, level, pbmt)
    if large["fault"] == DFAULT_NONE and large["ppn"] == 0x80000:
        raise SuperpageAcceptedError(
            f"PA 0x80001000 expected access fault, got {large}"
        )
    assert large["fault"] == DFAULT_ACCESS
