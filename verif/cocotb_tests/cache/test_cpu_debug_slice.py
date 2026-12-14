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

from cocotb_tests.cache.test_cpu_uncached_adapter import debug_byte_requests


class _DebugReadWidthError(AssertionError):
    """The second debug page was eligible for a dword fill."""


@cocotb.test(expect_error=_DebugReadWidthError)
async def cross_page_debug_byte_widens(dut: Any) -> None:
    """Keep the program buffer byte at slice offset 0x23 narrow, like offset 0x1f."""
    assert int(dut.CACHE_NORMAL_MEMORY.value)
    assert int(cocotb.packages.riscv_pkg.DebugSliceBase.value) == 0x17FE0
    attrs = await debug_byte_requests(dut)
    if attrs == (0x18000, 3, 14):
        raise _DebugReadWidthError(
            "debug byte 0x18003 became a cacheable dword at 0x18000"
        )
    assert attrs == (0x18003, 0, 2)
