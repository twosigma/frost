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

"""External errors survive every cache, arbiter, and coherence path."""

from typing import Any

import cocotb
from cocotb_tests.cache.line_scoreboard import drained
from cocotb_tests.cache.test_frost_cache import _port_transaction, _setup
from cocotb_tests.cache.test_frost_cache_dma import LoadQueueStub


@cocotb.test()
@drained
async def read_errors_all_clients_and_retry(dut: Any) -> None:
    """All four read clients propagate errors, retry and hit without LQ writes."""
    await _setup(dut)
    lq = LoadQueueStub(dut)
    for index, port in enumerate(("up", "iup", "wup", "dma")):
        addr = 0x80004000 + index * 0x1000
        dut.i_down_response_error.value = 1
        await _port_transaction(dut, port, write=False, addr=addr, expect_error=True)
        assert not int(dut.o_fatal_error.value), port
        dut.i_down_response_error.value = 0
        await _port_transaction(dut, port, write=False, addr=addr)
        # This time memory fails, but the successful retry must have filled
        # the shared cache. A hit does not create another bus transaction.
        dut.i_down_response_error.value = 1
        await _port_transaction(dut, port, write=False, addr=addr)
    lq.stop()
