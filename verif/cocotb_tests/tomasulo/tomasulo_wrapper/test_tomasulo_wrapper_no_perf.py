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

"""Exercise the decoded payload muxes and the disabled counter generate arm."""

from typing import Any

import cocotb

from cocotb_tests.clock_start import start_clock_low

from .dispatch_routes import check_wrapper_ports
from .tomasulo_interface import TomasuloInterface


@cocotb.test()
async def test_decoded_payload_and_disabled_counters(dut: Any) -> None:
    """A stalled ROB head must leave both disabled profiling outputs at zero."""
    start_clock_low(dut, 10, i_rst_n=0)
    interface = TomasuloInterface(dut)
    await interface.reset_dut()
    await check_wrapper_ports(interface, split=False, enabled=False)
