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


"""A relocated debug program buffer spans two pages of Normal memory."""

from typing import Any

import cocotb

from cocotb_tests.cache.test_cpu_uncached_adapter import Bench, debug_byte_requests


@cocotb.test()
async def cross_page_debug_byte_widens(dut: Any) -> None:
    """Keep the program buffer byte at slice offset 0x23 narrow, like offset 0x1f."""
    assert int(dut.CACHE_NORMAL_MEMORY.value)
    assert int(cocotb.packages.riscv_pkg.DebugSliceBase.value) == 0x17FE0
    assert await debug_byte_requests(dut) == (0x18003, 0, 2)


@cocotb.test()
async def second_page_debug_read_sizes(dut: Any) -> None:
    """Preserve halfword, word and dword reads on the second debug page."""
    assert int(dut.CACHE_NORMAL_MEMORY.value)
    assert int(cocotb.packages.riscv_pkg.DebugSliceBase.value) == 0x17FE0
    b = Bench(dut)
    await b.reset()
    for addr, size in ((0x18002, 1), (0x18004, 2), (0x18008, 3)):
        s = await b.step(read_enable=1, read_addr=addr, read_size=size)
        assert s["read_ready"]
        s = await b.step(read_enable=0, req_ready=1)
        assert s["req_valid"] and not s["req_write"]
        assert (s["req_addr"], s["req_size"], s["req_cache"]) == (addr, size, 2)
        data = (1 << (8 << size)) - 1
        await b.step(req_ready=0, resp_valid=1, resp_rdata=data << (8 * (addr & 63)))
        s = await b.step(resp_valid=0, read_resp_ready=1)
        assert s["read_valid"] and s["read_status"] == 0
        assert s["read_data"] == data << (8 * (addr & 7))
        assert (await b.step(read_resp_ready=0))["idle"]
