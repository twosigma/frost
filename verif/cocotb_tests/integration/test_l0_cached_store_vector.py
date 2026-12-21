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

"""Order plain cached stores that update L0 dwords against vector accesses.

A committed plain store to cached DDR updates a matching load-queue L0
dword, or allocates a full one (tomasulo_wrapper
ENABLE_L0_CACHED_STORE_UPDATE). Vector stores and loads reach the same
sector through the coherent home instead, which cuts or probes the hart's
copy of the line. Each case puts a scalar store and
a vector store or load to one 32-byte sector in program order, a few
instructions apart, and checks the scalar loads that follow, first without
and then after a fence, and a coherent DMA read of the sector against the
sequential result. The queued variants put two older stores to cold lines
ahead of the scalar store, so that its L0 update drains late.
"""

from collections import Counter
from typing import Any

import cocotb

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, load, store
from cocotb_tests.integration.test_l0_cached_store_race import (
    COLD,
    FENCE_RW,
    OLD,
    SECTOR,
    VALUE,
    VARIANTS,
    Race,
    dword,
    enabled,
    store_bytes,
)
from cocotb_tests.integration.test_rva23_memory import BOOT

COPY = SECTOR + 0x2000
VID = bytes(range(32))  # vid.v at SEW 8 over one VLEN 256 register
CSRS_MSTATUS = 0x3000A073  # csrs mstatus, x1 (x1 = 0x600: VS Dirty)
VSETVLI = 0x00067057  # vsetvli x0, x12, e8, m1, tu, mu (x12 = 32)
VID_V8 = 0x5208A457  # vid.v v8
VSE8_SECTOR = 0x02050427  # vse8.v v8, (x10)
VLE8_SECTOR = 0x02050487  # vle8.v v9, (x10)
VSE8_COPY = 0x020684A7  # vse8.v v9, (x13)
# scalar store then vector store, vector store then scalar store, and scalar
# store then a vector load copied out by a vector store elsewhere.
ORDERS = ("scalar_vse", "vse_scalar", "scalar_vle")
VARIANT_NAMES = (
    "partial_hit",
    "partial_miss",
    "full_alloc",
    "full_hit",
    "partial_hit_queued",
    "full_alloc_queued",
)


def program(variant: str, order: str, gap: int) -> tuple[list[int], dict[str, int]]:
    """Warm, run the scalar and vector pair, then reload with and without a fence.

    A queued variant puts two older stores to cold lines immediately ahead of
    the scalar store, as the DMA race does. They hold both of the write
    buffer's drain slots until one installs, so the scalar store's L0 update
    drains late. In vse_scalar they follow the vector store and the gap.
    """
    warm, offset, size, queued = VARIANTS[variant]
    body = literal(10, SECTOR) + literal(5, VALUE) + literal(13, COPY)
    body += literal(14, COLD)
    body += [addi(1, 0, 0x600), CSRS_MSTATUS, addi(12, 0, 32), VSETVLI, VID_V8]
    pcs = {"warm": BOOT + 4 * len(body)}
    body += [load(20 + d, 10, 8 * d, 3) for d in warm] + [FENCE_RW]
    scalar = store(5, 10, offset, size)
    cold = [store(5, 14, 0, 3), store(5, 14, 0x100, 3)] if queued else []
    between = [addi(0, 0, 0)] * gap
    body += {
        "scalar_vse": [*cold, scalar, *between, VSE8_SECTOR],
        "vse_scalar": [VSE8_SECTOR, *between, *cold, scalar],
        "scalar_vle": [*cold, scalar, *between, VLE8_SECTOR, VSE8_COPY],
    }[order]
    pcs["near"] = BOOT + 4 * len(body)
    body += [load(24 + d, 10, 8 * d, 3) for d in range(4)] + [FENCE_RW]
    pcs["far"] = BOOT + 4 * len(body)
    body += [load(24 + d, 10, 8 * d, 3) for d in range(4)]
    pcs["copy"] = BOOT + 4 * len(body)
    body += [load(28 + d, 13, 8 * d, 3) for d in range(4)]
    return body, pcs


def expected(variant: str, order: str) -> bytes:
    """Return the sector after the pair in program order."""
    _, offset, size, _ = VARIANTS[variant]
    image = bytearray(VID if order == "vse_scalar" else OLD)
    for byte, value in store_bytes(offset, size).items():
        image[byte] = value
    return bytes(VID if order == "scalar_vse" else image)


@cocotb.test()
async def cached_store_vector_order(dut: Any) -> None:
    """Order scalar stores and vector stores and loads within one sector."""
    total: Counter[str] = Counter()
    for order in ORDERS:
        for variant in VARIANT_NAMES:
            for gap in (0, 1, 3, 6):
                s = Race(dut)
                s.seed(SECTOR - 32, OLD + OLD + OLD)
                s.seed(COPY, bytes(32))
                body, pcs = program(variant, order, gap)
                await s.start(body)
                await s.finish(8000)
                s.watch = None
                image = expected(variant, order)
                case = (order, variant, gap)
                for d in range(4):
                    for key in ("near", "far"):
                        got = s.result(pcs[key] + 4 * d, 24 + d)
                        assert got == dword(image, d), (*case, key, d, hex(got))
                    copy = s.result(pcs["copy"] + 4 * d, 28 + d)
                    want = dword(image if order == "scalar_vle" else bytes(32), d)
                    assert copy == want, (*case, "copy", d, hex(copy))
                warm = VARIANTS[variant][0]
                for n, d in enumerate(warm):
                    assert s.result(pcs["warm"] + 4 * n, 20 + d) == dword(OLD, d)
                assert await s.readback(SECTOR, 32) == image, case
                total.update(s.events)
            dut._log.info("%s %s: %s", order, variant, dict(total))
    dut._log.info("all: %s", dict(total))
    # The home cuts the hart's line for the vector store.
    assert total["line_invalidate"]
    if enabled(dut):
        assert total["store_update_launch"] and total["store_served_l0_hit"]
    else:
        assert not total["store_update_launch"] and not total["store_served_l0_hit"]
