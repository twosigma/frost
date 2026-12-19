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

"""Page-edge DMA transfers with immediate software reuse of DONE descriptors."""

from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer
from cocotb_tests.boundary import Bins
from cocotb_tests.nic.dma_model import (
    DONE,
    ERR,
    FIRST,
    KIND_DATA,
    KIND_DESC,
    KIND_STATUS,
    LAST,
    LINE,
    TRUNC,
    DmaModel,
    desc_addr,
    post_desc,
    post_desc64,
)


def transfers(
    descriptor: int, status: int, address: int, length: int, rx: bool
) -> list[tuple[int, bool, int, int]]:
    """Predict direction, aligned line and exact write lanes from posted bytes."""
    lines: dict[int, int] = {}
    for byte in range(address, address + length):
        line = byte & -LINE
        lines[line] = lines.get(line, 0) | (1 << (byte - line))
    return [
        (KIND_DESC, False, descriptor & -LINE, 0),
        *((KIND_DATA, rx, line, mask if rx else 0) for line, mask in lines.items()),
        (KIND_STATUS, True, status & -LINE, 15 << (status % LINE)),
    ]


async def wait_done(
    model: DmaModel, bins: Bins, key: tuple, expected: list[tuple[int, bool, int, int]]
) -> None:
    """Stall the final data request and status, then sample each consuming edge."""
    dut = model.dut
    held = None
    stalls = {i: 0 for i in range(max(1, len(expected) - 2), len(expected))}
    index = 0
    for _ in range(1000):
        await FallingEdge(dut.i_clk)
        # The DMA model samples gap after falling-edge drivers have settled.
        valid = bool(dut.o_req_valid.value)
        assert held is None or valid, key
        if not valid:
            continue
        write = bool(dut.o_req_write.value)
        request = (
            int(dut.o_req_kind.value),
            write,
            int(dut.o_req_addr.value),
            int(dut.o_req_wstrb.value) if write else 0,
        )
        assert request == expected[index], (key, request, expected[index])
        offer = (
            request,
            int(dut.o_req_tag.value),
            int(dut.o_req_wdata.value) if write else 0,
        )
        assert held is None or held == offer, (key, held, offer)
        stall = index in stalls and stalls[index] < 4
        model.gap = float(stall)
        await RisingEdge(dut.i_clk)
        if stall:
            assert not dut.i_req_ready.value, key
            stalls[index] += 1
        if not dut.i_req_ready.value:
            held = offer
            continue
        held = None
        if index == 0:
            bins.accept(key)
        index += 1
        if index == len(expected):
            assert set(stalls.values()) == {4}
            assert model.status_inflight == 1 and not model.data_inflight
            await Timer(1, unit="ps")
            return
    raise AssertionError((key, index, stalls))


async def page_edges(
    dut: Any, env: Any, ring: int, page: int, rx: bool, wide: bool, bins: Bins
) -> None:
    """Recycle each slot on DONE before its delayed status acknowledgement."""
    post = post_desc64 if wide else post_desc
    mem = env.mem
    dut.i_size_log2.value = 2
    dut.i_wide_mode.value = int(wide)
    # Ring the first doorbell between sampling edges. A combinational
    # descriptor request can be consumed on the very next rising edge.
    await RisingEdge(dut.i_clk)
    await Timer(1, unit="ps")
    # Only one doorbell at a time so consecutive buffers can legally alias.
    # Reuse the same four slots with different lengths on each revolution.
    cases = page_cases()

    def prepare(n: int) -> None:
        distance, delta, _, slot = cases[n]
        flags = 0 if rx else FIRST | LAST
        post(mem, ring, slot, page - distance, flags | (distance + delta))

    for n in range(4):
        prepare(n)
    mem.write_bytes(page - LINE, bins.rng.randbytes(2 * LINE))
    frames = []
    completions = []
    requests = 0
    for n, key in enumerate(cases):
        distance, delta, generation, slot = key
        addr = page - distance
        length = distance + delta
        desc = desc_addr(ring, slot)
        status = desc + (12 if wide else 8)
        assert mem.read_word32(status) == 0
        # A zero-sized buffer is the negative control at page - 1.
        # Also truncate ordinary RX frames to the exact posted capacity.
        size = 60 if rx and (not length or generation == 1) else length
        pattern = 0xFF if (generation + slot) % 2 else 0
        data = bytes((pattern ^ (i * 13 & 255)) for i in range(size))
        flags = ERR if not length else TRUNC if size > length else 0
        expected_status = DONE | flags | (size if rx else 0)
        completions.append((flags >> 17, size))
        if not rx and length:
            mem.write_bytes(addr, data)
            frames.append(data)
        guard = bytearray(mem.read_bytes(page - LINE, 2 * LINE))
        guard[LINE - distance : LINE - distance + length] = data[:length]
        descriptors = bytearray(mem.read_bytes(ring, 64))
        descriptors[status - ring : status - ring + 4] = expected_status.to_bytes(
            4, "little"
        )
        wanted = transfers(desc, status, addr, length, rx)
        requests += len(wanted)
        dut.i_tail.value = (slot + 1) % 4
        source = cocotb.start_soon(env.push_frame(data)) if rx else None
        await wait_done(env.model, bins, key, wanted)
        assert len(env.model.log) == requests
        assert mem.read_bytes(ring, 64) == descriptors, key
        assert mem.read_bytes(page - LINE, 2 * LINE) == guard, key
        assert int(dut.o_head.value) == (slot + 1) % 4
        if n + 4 < len(cases):
            prepare(n + 4)
            assert mem.read_word32(status) == 0
        if source is not None:
            assert await source
    await env.wait_completions(len(cases))
    await env.wait_idle()
    assert not env.model.violations and not env.model.pending
    assert len(env.model.log) == requests
    assert len(env.completions) == len(cases)
    if not rx:
        assert (
            env.sink.frames == frames and not env.sink.aborted and not env.sink.current
        )
    for key, (flags, size), (want_flags, want_size) in zip(
        cases, env.completions, completions, strict=True
    ):
        bins.check(key, flags << 16 | size, want_flags << 16 | want_size)
    bins.report()
    env.stop()


def page_cases() -> list[tuple[int, int, int, int]]:
    """Cross each page distance and end offset with every descriptor slot."""
    return [
        (distance, (generation + slot) % 3 - 1, generation, slot)
        for distance in (1, 7, 31)
        for generation in range(3)
        for slot in range(4)
    ]


def page_bins(direction: str, wide: bool) -> Bins:
    """Count consumed descriptors by direction and address mode."""
    return Bins(f"{direction}{64 if wide else 32}", page_cases())
