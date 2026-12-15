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

"""Drive the AXI4-Lite checker's public pins with matched legal and bad traces."""

from dataclasses import dataclass
import os
from typing import Any

import cocotb
from cocotb.triggers import Timer


PAYLOADS = {
    "aw": {"addr": 0x120, "prot": 0b010},
    "w": {"data": 0x0123_4567_89AB_CDEF, "strb": 0x2D},
    "b": {"resp": 0b00},
    "ar": {"addr": 0x2D8, "prot": 0b100},
    "r": {"data": 0xFEDC_BA98_7654_3210, "resp": 0b10},
}
CHANGE_MASK = {
    "valid": 1,
    "addr": 8,
    "prot": 1,
    "data": 1 << 63,
    "strb": 0x80,
    "resp": 2,
}


@dataclass(frozen=True)
class Stall:
    """Handshakes before, alongside and after the selected channel's stall."""

    before: tuple[tuple[str, ...], ...] = ()
    alongside: tuple[str, ...] = ()
    after: tuple[str, ...] = ()


# The AW and W cases accept the other write channel while the target is held.
# B and R each have earlier accepted requests and a concurrent response on the
# other channel. Only the selected channel remains held in each of these traces.
STALLS = {
    "aw": Stall(alongside=("w", "ar"), after=("b", "r")),
    "w": Stall(alongside=("aw", "ar"), after=("b", "r")),
    "b": Stall(before=(("w", "ar"), ("aw",)), alongside=("r",)),
    "ar": Stall(alongside=("aw", "w"), after=("b", "r")),
    "r": Stall(before=(("aw", "ar"), ("w",)), alongside=("b",)),
}


async def cycle(
    dut: Any,
    accepted: tuple[str, ...] = (),
    *,
    stalled: tuple[str, ...] = (),
    reset: bool = False,
    change: tuple[str, str] | None = None,
) -> None:
    """Drive a cycle and check the scheduled transfers at the checker inputs."""
    dut.i_clk.value = 0
    dut.i_rst.value = int(reset)
    pins: dict[str, int] = {}
    for channel, payload in PAYLOADS.items():
        valid = channel in accepted or channel in stalled
        pins[f"{channel}valid"] = int(valid)
        pins[f"{channel}ready"] = int(channel in accepted)
        pins.update(
            {
                f"{channel}{field}": value if valid else 0
                for field, value in payload.items()
            }
        )
    if change is not None:
        channel, field = change
        pins[f"{channel}{field}"] ^= CHANGE_MASK[field]
    for pin, value in pins.items():
        getattr(dut, f"i_{pin}").value = value
    await Timer(1, unit="ns")

    offered = {
        channel for channel in PAYLOADS if int(getattr(dut, f"i_{channel}valid").value)
    }
    ready = {
        channel for channel in PAYLOADS if int(getattr(dut, f"i_{channel}ready").value)
    }
    expected_stalls = set(stalled)
    if change is not None and change[1] == "valid":
        expected_stalls.remove(change[0])
    assert offered & ready == set(accepted)
    assert offered - ready == expected_stalls
    if change is not None:
        dut._log.info("Injecting held AXI-Lite change on %s.%s", *change)
    dut.i_clk.value = 1
    await Timer(1, unit="ns")


async def run_trace(dut: Any, channel: str, field: str | None = None) -> None:
    """Reset with traffic pending, then run the selected stall and drain the bus."""
    await cycle(dut, reset=True)
    await cycle(dut, ("aw", "w", "ar"))
    await cycle(dut, stalled=tuple(PAYLOADS))
    # Reset discards live requests and responses. The idle release edge would
    # fail if the checker kept any of the five held offers across reset.
    await cycle(dut, reset=True)
    await cycle(dut)

    stall = STALLS[channel]
    for accepted in stall.before:
        await cycle(dut, accepted)
    await cycle(dut, stall.alongside, stalled=(channel,))
    # Withdraw VALID with READY still low. For payload cases, hold through
    # this cycle and change only the named field as READY rises next cycle.
    await cycle(
        dut, stalled=(channel,), change=(channel, "valid") if field == "valid" else None
    )
    payload_change = (
        (channel, field) if field is not None and field != "valid" else None
    )
    await cycle(dut, (channel,), change=payload_change)
    await cycle(dut, stall.after)
    await cycle(dut)


@cocotb.test()
@cocotb.parametrize(channel=tuple(STALLS))
async def test_held_channel(dut: Any, channel: str) -> None:
    """Stable VALID and payload survive backpressure through the accepting edge."""
    await run_trace(dut, channel)


@cocotb.test()
async def test_held_violation(dut: Any) -> None:
    """Change exactly one pin after a stalled offer, for an external assertion check."""
    channel, field = os.environ["FROST_AXIL_CHECKER_VIOLATION"].split(".")
    assert field == "valid" or field in PAYLOADS[channel], (channel, field)
    await run_trace(dut, channel, field)
