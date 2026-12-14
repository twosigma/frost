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

"""Check the ray tracer's picture at the CPU UART write interface."""

import base64
import binascii
import os
from typing import Any

import cocotb
from cocotb.triggers import RisingEdge

# Fixed answers for the one-sample renders from sw/apps/raytrace/host_reference.c.
RENDERS = {"small": (24, 12, 0xFCE9DA14), "full": (76, 44, 0x7D3F7E65)}
COARSE = 4


def check_frame(uart: bytes, size: str) -> None:
    """Verify both passes in transmission order, through the stop marker."""
    width, height, expected = RENDERS[size]
    lines = uart.replace(b"\r\n", b"\n").removesuffix(b"\n").split(b"\n")
    previews = range(0, height, COARSE)
    if len(lines) != 1 + len(previews) + height + 2:
        raise ValueError(f"Wrong number of ray tracer records: {len(lines)}")
    if lines[0] != f"FROST ray tracer {width}x{height}".encode():
        raise ValueError(f"Wrong ray tracer header: {lines[0]!r}")

    def pixels(line: bytes, label: str, count: int) -> bytes:
        if not line.startswith(f"{label} ".encode()) or len(line) != 4 + 4 * count:
            raise ValueError(f"Expected {label} with {count} pixels")
        rgb = base64.b64decode(line[4:], validate=True)
        if len(rgb) != 3 * count:
            raise ValueError(f"Partial pixel on {label}")
        return rgb

    blocks = range(0, width, COARSE)
    coarse = {
        y: pixels(lines[1 + i], f"C{y:02d}", len(blocks))
        for i, y in enumerate(previews)
    }
    crc = 0
    for y in range(height):
        row = pixels(lines[1 + len(previews) + y], f"P{y:02d}", width)
        if y in coarse and coarse[y] != b"".join(
            row[3 * x : 3 * x + 3] for x in blocks
        ):
            raise ValueError(f"Preview disagrees with row {y}")
        crc = binascii.crc32(row, crc)
    if crc != expected:
        raise ValueError(f"Received RGB CRC-32 {crc:#010x}, expected {expected:#010x}")
    if lines[-2:] != [
        f"Frame CRC-32 {expected:#010x} matches the reference.".encode(),
        b"<<PASS>>",
    ]:
        raise ValueError("Missing or incorrect ray tracer verdict")


@cocotb.test()
async def test_real_program(dut: Any) -> None:
    """Check a complete independent UART capture for each real-program run."""
    from cocotb_tests import test_real_program as program

    frames: list[bytearray] = []

    async def capture() -> None:
        platform = dut.cpu_and_memory_subsystem
        edge = RisingEdge(dut.i_clk)
        frame = None
        while True:
            await edge
            if not int(dut.i_rst_n.value):
                frame = None
            elif int(platform.o_uart_wr_en.value):
                if frame is None:
                    frame = bytearray()
                    frames.append(frame)
                frame.append(int(platform.o_uart_wr_data.value))

    task = cocotb.start_soon(capture())
    try:
        await program.test_real_program.func(dut)
    finally:
        task.cancel()
    if not frames or len(frames) != program.NUM_RUNS:
        raise AssertionError(
            f"Received {len(frames)} frames for {program.NUM_RUNS} runs"
        )
    for run, frame in enumerate(frames, 1):
        check_frame(bytes(frame), os.environ.get("RAYTRACE_SIZE", "small"))
        cocotb.log.info("Run %d verified the received ray tracer pixels", run)
