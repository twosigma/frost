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

"""Cycle and byte scoreboard for the real two- or four-lane BF16 executor."""

from collections.abc import Iterable
from dataclasses import replace
from itertools import product
import os
import random
from typing import Any

import cocotb
from cocotb.triggers import FallingEdge, RisingEdge, Timer

from models.bf16_ref import (
    GROUPS,
    MAC_CASES,
    VF,
    VV,
    WIDEN,
    Image,
    arithmetic,
    box,
    decode,
    execute,
    fields,
    geometry,
    probe,
    unbox,
)
from models.bf16_softfloat import softfloat

from .test_vec_engine import start_clock_in_reset

# v16, disjoint sources v8 and v4, scalar f0. Narrowing reads v8-v15 at m4.
FORMS = (0x4A8E9857, 0x4A869857, 0xEE821857, 0xEE805857)


def _cases(vlen: int) -> Any:
    rng = random.Random(257)
    data = rng.randbytes(vlen * 4)
    if vlen in (256, 512):
        size = vlen // 8
        for word in (0x48A69457, 0x488E9457):
            for vl, start in ((3, 1), (3, 3), (0, 1), (size, 0), (size, size // 2 + 1)):
                image = probe(word, vlen=vlen, vt=9, vl=vl, start=start)
                yield image, [word]
                yield image, [(word & ~(31 << 20)) | (16 << 20)]
        for word in (0x4AA69457, 0x4A8E9457):
            yield Image(data, vt=9, vl=size), [word]
        for vl, start in ((1, 0), (0, 0), (1, 1)):
            yield probe(0xEC405457, vlen=vlen, vl=vl, start=start), [0xEC405457]
        for scalar in (
            box(0x7F81, 16),
            box(0x3F800000, 32),
            *(box(0x7F81, 16) ^ (1 << bit) for bit in range(16, 64)),
        ):
            yield Image(bytes([1]) + data[1:], (scalar,) + (0,) * 31), [0xEC405457]
        for x, y, z, mode, _, _ in MAC_CASES:
            for mask, start, vl in ((1, 0, 1), (0, 0, 1), (2, 1, 2), (1, 0, 0)):
                regs = bytearray(32 * size)
                regs[0] = mask
                regs[4 * size : 4 * size + 2] = y.to_bytes(2, "little")
                regs[8 * size : 8 * size + 2] = x.to_bytes(2, "little")
                regs[16 * size : 16 * size + 4] = z.to_bytes(4, "little")
                image = Image(
                    bytes(regs), (box(y, 16),) + (0,) * 31, vl=vl, start=start, frm=mode
                )
                yield image, [0xEC821857]
                yield image, [0xEC805857]
        # Three owners wrap the FIFO and reuse slot 0. The second sequence
        # cannot sample old vd until the preceding owner's final physical write.
        yield Image(data, vt=10, vl=2 * size), [0xEE821857, 0xEE821C57, 0xEE821857]
        yield Image(data, vt=10, vl=2 * size), [0xEE821857] * 3
    for lm, (_, _, scale) in GROUPS.items():
        n = vlen // 64 * scale
        # The short run keeps the lengths next to each register boundary.
        step = vlen // 32
        short = os.getenv("FROST_BF16_BOUNDARIES") == "1"
        lengths = [
            length
            for length in range(n + 1)
            if not short or length % step in (0, 1, step - 1)
        ]
        for word, length in product(FORMS, lengths):
            for policy in ((length + length // step) % 4,) if short else range(4):
                # Factor lengths and starts by default. The full sweep crosses
                # every pair for each mask and tail policy.
                starts = (
                    range(n)
                    if os.getenv("FROST_BF16_EXHAUSTIVE") == "1"
                    else (0, (length + 7) % n, (n - 1 - length) % n)
                )
                for start, masked in product(starts, (False, True)):
                    masks = (
                        0,
                        (1 << n) - 1,
                        (1 << n) // 3,
                        1,
                        1 << (n - 1),
                        rng.getrandbits(n),
                    )
                    mask = masks[(start + length + policy) % len(masks)]
                    vrf = mask.to_bytes(vlen // 8, "little") + data[vlen // 8 :]
                    image = Image(
                        vrf,
                        (box(rng.getrandbits(16), 16),) + (0,) * 31,
                        8 | lm | policy << 6,
                        length,
                        start,
                        (start + length + policy) % 5,
                    )
                    yield image, [word ^ (int(masked) << 25)]


@cocotb.test()
async def score_stream(dut: Any) -> None:
    """Compare pre-edge launches, flags, owners, register samples and actual W0 writes."""
    assert int(dut.Bf16Rolling.value) == int(os.environ["FROST_EXPECT_BF16_ROLLING"])
    await check_stream(dut, _cases(len(dut.o_wdata)))


async def check_stream(dut: Any, cases: Iterable[tuple[Image, list[int]]]) -> None:
    """Score a sequence of BF16 programs from acceptance through idle."""
    vlen = len(dut.o_wdata)
    size = vlen // 8
    lanes = int(dut.LANES.value)
    registered = int(dut.VRF_REG_DATA.value)
    bf_rolling = bool(int(dut.Bf16Rolling.value))
    fp_rolling = bool(int(dut.Rolling.value))
    for pin in (
        "valid",
        "prepare",
        "rdata",
        "next_a",
        "next_b",
        "overlap",
        "rw_mask",
        "wr_mask",
        "next_a_rw_mask",
        "next_a_wr_mask",
        "next_b_rw_mask",
        "next_b_wr_mask",
    ):
        getattr(dut, "i_" + pin).value = 0
    start_clock_in_reset(dut, 10)
    for _ in range(3):
        await FallingEdge(dut.i_clk)
    dut.i_rst.value = 0
    owner = 0
    for count, (image, words) in enumerate(cases):
        memory = bytearray(image.vrf)
        samples = 0
        index = 0
        launches: dict[int, int] = {}
        returns: dict[int, tuple[int, int, int, int]] = {}
        writes: dict[int, tuple[int, int, int, int]] = {}
        done: dict[int, tuple[int, int]] = {}
        finish = -1
        for cycle in range(1024):
            dut.i_valid.value = 0
            if index < len(words):
                word = words[index]
                op = decode(word)
                assert op is not None
                d, a, b, vm = fields(word)
                shape = geometry(word, image.vt, image.vl, image.start, vlen)
                assert shape
                rw, wr = shape.masks()
                dut.i_rw_mask.value = rw
                dut.i_wr_mask.value = wr
                dut.i_insn.value = word
                dut.i_sew.value = 1
                dut.i_vl.value = image.vl
                dut.i_vstart.value = image.start
                dut.i_scalar.value = image.fp[b]
                dut.i_frm.value = image.frm
                dut.i_overlap.value = 1
                dut.i_prepare.value = 1
                await Timer(1, unit="ns")
                if int(dut.o_ready.value):
                    dut.i_valid.value = 1
                    assert int(dut.context_id.value) == owner
                    expected = execute(word, image, check=softfloat)
                    assert not expected.trap
                    bw = 4 if (lanes == 4 and op in (VV, VF)) else 2
                    uses_bf_roll = (
                        bf_rolling and image.start == 0 and image.vl > vlen // 32
                    )
                    uses_fp_roll = (
                        fp_rolling
                        and not bf_rolling
                        and (lanes == 4 or op in (VV, VF, WIDEN))
                        and image.start == 0
                        and image.vl > vlen // 32
                    )
                    advance = uses_bf_roll or uses_fp_roll
                    roll_short = uses_fp_roll and vlen // 32 == 2 * bw
                    first = (
                        (6 + 2 * registered)
                        if image.start
                        else ((4 if roll_short else 3) + registered)
                    )
                    last = cycle + 3 + registered
                    start_aligned = image.start & ~(bw - 1)
                    for i in range(
                        start_aligned, image.vl if image.start < image.vl else 0, bw
                    ):
                        groups = (i * 4 // size) - (image.start * 4 // size)
                        t = cycle + first + (i - start_aligned) // bw
                        if not advance:
                            t += groups * (3 + registered)
                        last = max(last, t)
                        active = addr = enable = data = results = flags = 0
                        for lane in range(bw):
                            j = i + lane
                            if not image.active(j, vm):
                                continue
                            active |= 1 << lane
                            x = image.read(a, j, shape.aw)
                            y = (
                                image.read(b, j, 2)
                                if op == VV
                                else unbox(image.fp[b], 16)
                                if op == VF
                                else 0
                            )
                            z = image.read(d, j, 4) if op in (VV, VF) else 0
                            result, raised = arithmetic(op, x, y, z, image.frm)
                            results |= result << (64 * lane)
                            flags |= raised << (5 * lane)
                            addr, byte = divmod(d * size + j * shape.dw, size)
                            enable |= ((1 << shape.dw) - 1) << byte
                            data |= result << (8 * byte)
                        if active:
                            assert t not in launches
                            launches[t] = active
                            returns[t + 9] = active, results, flags, owner
                            writes[t + 10] = addr, enable, data, owner
                            last = t + 10
                    finish = max(finish + 1, last + 1)
                    done[finish] = owner, expected.delta
                    owner ^= 1
                    image = replace(expected.after, frm=(image.frm + 1) % 5)
                    index += 1
            else:
                dut.i_prepare.value = 0
                dut.i_scalar.value = 0
                dut.i_frm.value = 7
            await Timer(1, unit="ns")
            assert int(dut.lane_launch.value) == launches.get(cycle, 0), (
                count,
                cycle,
                words,
            )
            assert int(dut.lane_returns.value) == returns.get(cycle, (0, 0, 0, 0))[0]
            if cycle in returns:
                active, results, flags, slot = returns[cycle]
                for lane in range(lanes):
                    if active >> lane & 1:
                        for bus, width, bits in (
                            (dut.lane_results, 64, results),
                            (dut.lane_exceptions, 5, flags),
                        ):
                            assert ((int(bus.value) ^ bits) >> (lane * width)) % (
                                1 << width
                            ) == 0
            assert int(dut.stream_result.value) == (cycle in returns)
            if cycle in returns:
                _, _, flags, slot = returns[cycle]
                expected_flags = 0
                for lane in range(lanes):
                    expected_flags |= (flags >> (5 * lane)) & 31
                assert int(dut.beat_flags.value) == expected_flags
                assert int(dut.head_context_q.value) == slot
            addresses = int(dut.o_raddr.value)
            reads = 0
            for port in range(4):
                offset = ((addresses >> (5 * port)) & 31) * size
                reads |= int.from_bytes(memory[offset : offset + size], "little") << (
                    port * vlen
                )
            assert int(dut.o_we.value) == (cycle in writes)
            if cycle in writes:
                addr, enable, data, slot = writes[cycle]
                assert int(dut.stream_context_q.value) == slot
                assert (int(dut.o_waddr.value), int(dut.o_wbe.value)) == (addr, enable)
                for k in range(size):
                    if enable >> k & 1:
                        got = int(dut.o_wdata.value) >> (k * 8) & 255
                        assert got == data >> (k * 8) & 255
                        memory[addr * size + k] = got
            assert int(dut.context_done.value) == (cycle in done)
            assert int(dut.o_flags_valid.value) == bool(done.get(cycle, (0, 0))[1])
            if cycle in done:
                slot, flags = done[cycle]
                assert int(dut.context_done_id.value) == slot
                if flags:
                    assert int(dut.o_flags.value) == flags and not int(dut.o_idle.value)
            if index == len(words) and cycle > finish:
                assert int(dut.o_idle.value) and memory == image.vrf
                break
            await RisingEdge(dut.i_clk)
            await Timer(1, unit="ns")
            dut.i_rdata.value = samples if registered else reads
            samples = reads
            await FallingEdge(dut.i_clk)
        else:
            raise AssertionError(("stream did not drain", words, count))
