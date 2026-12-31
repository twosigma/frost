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

"""Clock startup for cocotb unit benches."""

from typing import Any

from cocotb.clock import Clock
from cocotb.handle import Immediate


def start_clock_low(dut: Any, period_ns: int, **held_inputs: int) -> Clock:
    """Drive the held inputs and return the clock started low, defaulting to i_rst=1."""
    # Random-start evaluation can run clocked logic before queued writes apply.
    signal = dut.i_clk
    signal.value = Immediate(0)
    for pin, value in (held_inputs or {"i_rst": 1}).items():
        getattr(dut, pin).value = Immediate(value)
    clock = Clock(signal, period_ns, unit="ns")
    clock.start(start_high=False)
    return clock
