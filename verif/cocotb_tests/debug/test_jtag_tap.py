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

"""Walk the TAP graph and score serial scans through its external pins.

The TAP has no TDO output enable. Outside Shift-IR, TDO follows the selected
data register in every state, and the bench checks it on every falling edge.
IEEE 1149.1 requires high impedance outside Shift-IR and Shift-DR; that is
left to the pad, or to the FPGA's own TAP.
"""

from itertools import product
from typing import Any

import cocotb
from cocotb.triggers import Timer

# IEEE 1149.1 state diagram. Each pair lists the TMS=0 and TMS=1 arcs.
NEXT = {
    "reset": ("idle", "reset"),
    "idle": ("idle", "select_dr"),
    "select_dr": ("capture_dr", "select_ir"),
    "select_ir": ("capture_ir", "reset"),
}
for path in ("ir", "dr"):
    NEXT.update(
        {
            f"capture_{path}": (f"shift_{path}", f"exit1_{path}"),
            f"shift_{path}": (f"shift_{path}", f"exit1_{path}"),
            f"exit1_{path}": (f"pause_{path}", f"update_{path}"),
            f"pause_{path}": (f"pause_{path}", f"exit2_{path}"),
            f"exit2_{path}": (f"shift_{path}", f"update_{path}"),
            f"update_{path}": ("idle", "select_dr"),
        }
    )


def _bits(value: int, width: int) -> list[int]:
    return [(value >> i) & 1 for i in range(width)]


@cocotb.test(timeout_time=100, timeout_unit="us")
async def tap_scans(dut: Any) -> None:
    """Exercise both exits of every state and check TDO around every edge."""
    dut.i_tck.value = 0
    dut.i_trst_n.value = 0
    dut.i_tms.value = dut.i_tdi.value = 0
    dut.i_tdo_dtmcs.value = dut.i_tdo_dmi.value = 0
    await Timer(2, unit="ns")
    dut.i_trst_n.value = 1
    state = "reset"
    ir = 1
    ir_bits: list[int] = []
    # The IDCODE and bypass registers are unknown until the first Capture-DR.
    idcode_dr: list[int] = []
    bypass_dr: list[int] = []
    arcs = set()
    launch_states: set[str] = set()
    updates = 0

    def check() -> None:
        actual = (
            dut.o_tlr,
            dut.o_capture,
            dut.o_shift,
            dut.o_update,
            dut.o_sel_dtmcs,
            dut.o_sel_dmi,
        )
        assert tuple(bool(pin.value) for pin in actual) == (
            state == "reset",
            state == "capture_dr",
            state == "shift_dr",
            state == "update_dr",
            ir == 16,
            ir == 17,
        ), (state, ir)

    async def edge(tms: int, tdi: int = 0, reply: int = 0) -> int:
        nonlocal state, ir, ir_bits, idcode_dr, bypass_dr, updates
        arcs.add((state, tms))
        dut.i_tms.value = tms
        dut.i_tdi.value = tdi
        # Toggle the external sources away from falling TCK. The value
        # launched on the preceding falling edge must remain on TDO.
        old = int(dut.o_tdo.value)
        dut.i_tdo_dmi.value = 1 - reply
        dut.i_tdo_dtmcs.value = reply
        await Timer(2, unit="ns")
        check()
        assert int(dut.o_tdo.value) == old
        updates += int(dut.o_update.value)
        if state == "capture_ir":
            ir_bits = _bits(1, 5)
        elif state == "shift_ir":
            ir_bits = ir_bits[1:] + [tdi]
        elif state == "capture_dr":
            idcode_dr, bypass_dr = idcode, [0]
        elif state == "shift_dr":
            idcode_dr, bypass_dr = idcode_dr[1:] + [tdi], [tdi]
        dut.i_tck.value = 1
        state = NEXT[state][tms]
        await Timer(2, unit="ns")
        check()
        assert int(dut.o_tdo.value) == old
        dut.i_tdo_dmi.value = reply
        dut.i_tdo_dtmcs.value = 1 - reply
        await Timer(1, unit="ns")
        assert int(dut.o_tdo.value) == old
        # The falling edge launches TDO before a new instruction takes effect.
        if state == "shift_ir":
            launch = ir_bits[:1]
        elif ir in (16, 17):
            launch = [reply if ir == 17 else 1 - reply]
        else:
            launch = (idcode_dr if ir == 1 else bypass_dr)[:1]
        dut.i_tck.value = 0
        if state == "update_ir":
            ir = sum(b << n for n, b in enumerate(ir_bits))
        elif state == "reset":
            ir = 1
        await Timer(2, unit="ns")
        check()
        out = int(dut.o_tdo.value)
        if launch:
            launch_states.add(state)
            assert [out] == launch, (state, ir, out)
        return out

    async def walk(tms: str) -> None:
        for level in tms:
            await edge(int(level))

    response = _bits(0x9AC56D41, 32)
    idcode = _bits(0x1F057093, 32)

    async def scan(instruction: bool, sent: list[int], expected: list[int]) -> None:
        before = updates
        assert state == "idle"
        await walk("110" if instruction else "10")
        actual = []
        for n in range(len(sent)):
            if n == 0:
                # Leave Capture for Shift, launching bit zero.
                out = await edge(0, reply=response[n])
            elif n == 3:
                # Shift bit two on the way to Pause. No update or extra
                # shift may occur while returning via Exit2.
                await edge(1, sent[n - 1])
                await walk("001")
                out = await edge(0, reply=response[n])
            else:
                out = await edge(0, sent[n - 1], response[n])
            actual.append(out)
        await edge(1, sent[-1])
        await walk("10")
        assert actual == expected, (ir, actual, expected)
        assert updates == before + int(not instruction)

    # Shortest pin sequences from reset to every state, including updates
    # reached from Capture without a shift.
    paths = {"reset": ""}
    for _ in range(len(NEXT)):
        for src, prefix in list(paths.items()):
            for tms, dst in enumerate(NEXT[src]):
                paths.setdefault(dst, prefix + str(tms))
    for src, tms in product(paths, (0, 1)):
        await walk(paths[src])
        await edge(tms)
        await walk("11111")
        assert dut.o_tlr.value
    assert arcs == set(product(NEXT, (0, 1)))

    await edge(0)
    pattern = _bits(0xA5C39E61, 32)
    await scan(False, pattern, idcode)
    for opcode in range(32):
        sent = [1, 0, 1] + _bits(opcode, 5)
        await scan(True, sent, _bits(1, 5) + sent[:-5])
        if opcode == 1:
            await scan(False, pattern, idcode)
        elif opcode in (16, 17):
            await scan(
                False, pattern, response if opcode == 17 else [1 - b for b in response]
            )
        else:
            await scan(False, pattern, [0] + pattern[:-1])
    # Reset from Shift-DR with a nondefault instruction. Read back the
    # reset selection to distinguish IDCODE from an unselected bypass.
    await walk("100111110")
    await scan(False, pattern, idcode)
    assert launch_states == set(NEXT)

    # Assert TRST in Shift-DR with DMI selected and TCK stopped. Both the
    # state and the instruction must reset before the next clock edge.
    await scan(True, _bits(17, 5), _bits(1, 5))
    await walk("100")
    assert state == "shift_dr" and dut.o_sel_dmi.value
    dut.i_trst_n.value = 0
    await Timer(2, unit="ns")
    state, ir = "reset", 1
    check()
    dut.i_trst_n.value = 1
    await edge(0)
    await scan(False, pattern, idcode)
