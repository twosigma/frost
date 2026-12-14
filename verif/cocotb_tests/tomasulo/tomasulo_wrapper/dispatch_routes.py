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

"""Exercise the combinational router and the payload muxes in its actual caller."""

from itertools import product
from typing import Any

from cocotb.triggers import Timer

from cocotb_tests.tomasulo.reorder_buffer.reorder_buffer_model import AllocationRequest
from cocotb_tests.tomasulo.reservation_station.rs_interface import pack_rs_dispatch
from .tomasulo_interface import TomasuloInterface
from .tomasulo_model import RS_FP, RS_INT, RS_MEM, RS_MUL, RS_NONE

STATIONS = {RS_INT: "int", RS_MUL: "mul", RS_MEM: "mem", RS_FP: "fp"}
TYPES = (*STATIONS, RS_NONE)


def packet(kind: int, source: int, valid: bool) -> int:
    """Distinguish each bus, station and slot even when both slots target one RS."""
    return pack_rs_dispatch(
        valid=valid,
        rs_type=kind,
        rob_tag=source,
        src1_value=0xCAFE_0000_0000_0000 | source,
        src2_tag=31 - source,
        pc=0x1000 + 4 * source,
    )


def drive_hold(dut: Any, held: int) -> None:
    """Keep any per-station register copies equal to the common recovery hold."""
    dut.i_backend_recovery_hold.value = held
    if hasattr(dut, "i_station_backend_recovery_hold"):
        dut.i_station_backend_recovery_hold.value = 0xF if held else 0


async def check_routes(dut: Any, *, split: bool, wrapper: bool = False) -> None:
    """Sample all 200 combinations before the wrapper's next active edge."""
    router = dut.dispatch_rs_router_inst if wrapper else dut
    valid_bit = pack_rs_dispatch(valid=True)
    for first, second, v1, v2, held in product(
        TYPES, TYPES, range(2), range(2), range(2)
    ):
        label = f"{first=}, {second=}, {v1=}, {v2=}, {held=}, {split=}"
        drive_hold(dut, held)
        # Deliberately disagree on the unused input family. In split mode
        # the INT copy keeps slot one's actual type even with valid clear.
        other = RS_MUL if first == RS_INT else RS_INT
        bus = packet(other if split else first, 1, not v1 if split else bool(v1))
        dut.i_rs_dispatch.value = bus
        copies = {}
        for station, name in STATIONS.items():
            kind = first if split else other
            selected = bool(v1 if split else not v1) and station == kind
            copies[name] = packet(kind, 4 + station, selected)
            copies[name + "_2"] = packet(
                second, 8 + station, bool(v2) and station == second
            )
            getattr(dut, f"i_{name}_rs_dispatch").value = copies[name]
            getattr(dut, f"i_{name}_rs_dispatch_2").value = copies[name + "_2"]
        await Timer(1, unit="ps")

        for station, name in STATIONS.items():
            intent = station == first and not held
            assert int(getattr(router, f"o_{name}_rs_intent_1").value) == intent, (
                label,
                name,
            )
            for suffix, valid in (
                ("", v1 and intent),
                ("_2", split and v2 and station == second and not held),
            ):
                actual = getattr(router, f"o_{name}_rs_dispatch_valid{suffix}")
                assert int(actual.value) == valid, (label, name, suffix)
                if not wrapper:
                    continue
                # The CPU serializes FP compute. The wrapper ties off the
                # second FP packet even though the router decodes its pin.
                if station == RS_FP and suffix:
                    assert int(dut.fp_rs_dispatch_to_rs_2.value) == 0
                    continue
                payload = copies[name + suffix] if split else (0 if suffix else bus)
                expected = (payload & ~valid_bit) | (valid_bit if valid else 0)
                actual = getattr(dut, f"{name}_rs_dispatch{suffix}")
                assert int(actual.value) == expected, (label, name, suffix)


async def check_wrapper_ports(
    interface: TomasuloInterface, *, split: bool, enabled: bool
) -> None:
    """Check routing, then use the same nonzero stimulus in both counter builds."""
    dut = interface.dut
    await check_routes(dut, split=split, wrapper=True)
    interface.clear_rs_dispatch()
    interface.clear_split_rs_dispatch()
    interface.clear_split_rs_dispatch_2()
    drive_hold(dut, 0)
    await interface.step()

    # An unfinished integer operation contributes exactly one per cycle to
    # both the head-wait and ROB occupancy counters. No RS entry can issue.
    await interface.dispatch(AllocationRequest(pc=0x4000, rs_type=RS_INT))
    assert interface.rob_count == 1
    for cycle in range(1, 6):
        dut.i_perf_snapshot_capture.value = int(cycle == 4)
        await interface.step()
        pulses = int(dut.o_perf_event_pulse_q.value)
        if enabled:
            assert pulses & (1 << 25 | 1) == (1 << 25 | 1)
        else:
            assert pulses == 0
    for index in range(64):
        dut.i_perf_counter_select.value = index
        await Timer(1, unit="ps")
        if not enabled or index in (0, 25):
            assert int(dut.o_perf_counter_data.value) == (4 if enabled else 0), index
