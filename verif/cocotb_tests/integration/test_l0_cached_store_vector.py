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
copy of the line. Each cached_store_vector_order case puts a scalar store and
a vector store or load to one 32-byte sector in program order, a few
instructions apart, and checks the scalar loads that follow, first without
and then after a fence, and a coherent DMA read of the sector against the
sequential result. The queued variants put two older stores to cold lines
ahead of the scalar store, so that its L0 update drains late. A second test
checks LR/SC in both memories, cached AMOs and coherent DMA message passing.
"""

from collections import Counter
from typing import Any

import cocotb
from testrig import atomics

from cocotb_tests.integration.test_coherent_cpu_faults import literal
from cocotb_tests.integration.test_cpu_top import addi, load, store
from cocotb_tests.integration.test_l0_cached_store_race import (
    COLD,
    DMA,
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


def _vse8(vs3: int, rs1: int) -> int:
    """Encode unmasked unit-stride vse8.v vs3, (rs1)."""
    return (1 << 25) | (rs1 << 15) | (vs3 << 7) | 0x27


def _vle8(vd: int, rs1: int) -> int:
    """Encode unmasked unit-stride vle8.v vd, (rs1)."""
    return (1 << 25) | (rs1 << 15) | (vd << 7) | 0x07


@cocotb.test()
async def scalar_atomics_under_posted_vector_traffic(dut: Any) -> None:
    """Check LR/SC in both memories and cached AMOs with vector traffic and DMA."""
    # Part 1: cached DDR LR.{W,D} -> un-fenced posted VSE8 / VLE8 -> SC.{W,D}.
    # VSE8 to the reserved 32B sector (+0, +16) invalidates the reservation and
    # keeps vector bytes; VSE8 to adjacent sectors (+32, +64) and VLE8 at +0
    # preserve the reservation so SC succeeds.
    vmem_busy_at_sc_head = 0
    for width in (4, 8):
        for kind, offset, expect_sc in (
            ("vse", 0, 1),
            ("vse", 16, 1),
            ("vse", 32, 0),
            ("vse", 64, 0),
            ("vle", 0, 0),
        ):
            s = Race(dut)
            s.seed(SECTOR - 32, OLD + OLD + OLD + OLD)
            s.seed(COPY, bytes(32))
            s.seed(COLD, bytes(32))
            body = literal(10, SECTOR) + literal(11, SECTOR + offset)
            body += literal(13, COPY) + literal(14, COLD) + literal(5, VALUE)
            body += literal(6, dword(OLD, 0))
            body += [addi(1, 0, 0x600), CSRS_MSTATUS, addi(12, 0, 32), VSETVLI, VID_V8]
            # Keep SECTOR Modified in L1D so an un-gated SC can hit the fast
            # local L1D path if i_vmem_quiet is ignored while a cold VSE8 stalls.
            body += [store(6, 10, 0, 3), FENCE_RW]
            lr_pc = BOOT + 4 * len(body)
            body.append(atomics.lr(21, 10, width).word)
            if kind == "vse":
                if offset in (0, 16):
                    body.append(_vse8(8, 14))
                body.append(_vse8(8, 11))
            else:
                body.append(_vle8(9, 11))
            sc_pc = BOOT + 4 * len(body)
            body.append(atomics.sc(22, 5, 10, width).word)
            if kind == "vle":
                body.append(_vse8(9, 13))
            body.append(FENCE_RW)

            def watch_sc(race: Race = s) -> None:
                nonlocal vmem_busy_at_sc_head
                w = race.wrapper
                if int(w.sc_pending_unit_inst.sct_head_ready.value) and not int(
                    w.i_vmem_quiet.value
                ):
                    vmem_busy_at_sc_head += 1

            s.extra = watch_sc
            await s.start(body)
            await s.finish(8000)
            s.watch = None
            sc_res = s.result(sc_pc, 22)
            assert sc_res == expect_sc, (width, kind, offset, sc_res, expect_sc)
            want_lr = int.from_bytes(OLD[:width], "little")
            if width == 4 and want_lr & 0x8000_0000:
                want_lr |= ~0xFFFF_FFFF & ((1 << 64) - 1)
            assert s.result(lr_pc, 21) == want_lr
            sec0 = await s.readback(SECTOR, 32)
            if kind == "vse" and offset == 0:
                assert sec0 == VID, (width, sec0.hex())
            elif kind == "vse" and offset == 16:
                assert sec0 == OLD[:16] + VID[:16], (width, sec0.hex())
            else:
                want0 = bytearray(OLD)
                want0[:width] = (VALUE & ((1 << (8 * width)) - 1)).to_bytes(
                    width, "little"
                )
                assert sec0 == bytes(want0), (width, kind, offset, sec0.hex())
                if kind == "vle":
                    assert await s.readback(COPY, 32) == OLD
    assert vmem_busy_at_sc_head > 0, "No SC head overlapped active vector memory"

    # Part 2: un-fenced posted VSE8 -> cached LR.D & AMOADD.D (RAW) and
    # VLE8 -> AMOSWAP.D (WAR) with warm L0/L1D.
    s = Race(dut)
    s.seed(SECTOR, OLD)
    s.seed(COPY, bytes(32))
    body = literal(10, SECTOR) + literal(13, COPY) + literal(5, 0x1111_2222_3333_4444)
    body += literal(6, VALUE)
    body += [addi(1, 0, 0x600), CSRS_MSTATUS, addi(12, 0, 32), VSETVLI, VID_V8]
    # Warm L0/L1D with OLD so an un-held LR/AMO would see stale bytes.
    body += [load(20, 10, 0, 3), FENCE_RW]
    body.append(_vse8(8, 10))
    lr_pc = BOOT + 4 * len(body)
    body.append(atomics.lr(21, 10, 8).word)
    amo_pc = BOOT + 4 * len(body)
    body.append(atomics.amo("amoadd", 22, 5, 10, 8).word)
    # WAR: VLE8 reads the post-AMOADD value before AMOSWAP overwrites it.
    body.append(_vle8(9, 10))
    swap_pc = BOOT + 4 * len(body)
    body.append(atomics.amo("amoswap", 23, 6, 10, 8).word)
    body += [_vse8(9, 13), FENCE_RW]
    await s.start(body)
    await s.finish(8000)
    s.watch = None
    vid0 = dword(VID, 0)
    added0 = (vid0 + 0x1111_2222_3333_4444) & ((1 << 64) - 1)
    assert s.result(lr_pc, 21) == vid0
    assert s.result(amo_pc, 22) == vid0
    assert s.result(swap_pc, 23) == added0
    copy_img = await s.readback(COPY, 32)
    assert dword(copy_img, 0) == added0 and copy_img[8:] == VID[8:]
    sec_img = await s.readback(SECTOR, 32)
    assert dword(sec_img, 0) == VALUE and sec_img[8:] == VID[8:]

    # Part 3: Low-BRAM (0x10000) LR.D -> VSE8 at +0 (SC fails) vs +64 (SC succeeds).
    bram = 0x10000
    for offset, expect_sc in ((0, 1), (64, 0)):
        s = Race(dut)
        s.seed(bram, OLD + OLD + OLD)
        body = literal(10, bram) + literal(11, bram + offset) + literal(5, VALUE)
        body += [addi(1, 0, 0x600), CSRS_MSTATUS, addi(12, 0, 32), VSETVLI, VID_V8]
        body.append(atomics.lr(21, 10, 8).word)
        body.append(_vse8(8, 11))
        sc_pc = BOOT + 4 * len(body)
        body.append(atomics.sc(22, 5, 10, 8).word)
        body.append(FENCE_RW)
        rd_pc = BOOT + 4 * len(body)
        body.append(load(23, 10, 0, 3))
        await s.start(body)
        await s.finish(8000)
        s.watch = None
        assert s.result(sc_pc, 22) == expect_sc, (offset, s.result(sc_pc, 22))
        assert s.result(rd_pc, 23) == (dword(VID, 0) if offset == 0 else VALUE)

    # Part 4: release/acquire message passing between vector memory and coherent DMA
    # with no FENCE: (a) VSE8 -> AMOSWAP.D.rl -> DMA readback; (b) DMA write ->
    # LR.D.aq spin -> VLE8 -> VSE8 copy.
    data_tx = SECTOR + 0x400
    flag_tx = SECTOR + 0x440
    data_rx = SECTOR + 0x480
    flag_rx = SECTOR + 0x4C0
    copy_rx = SECTOR + 0x500
    s = Race(dut)
    for addr in (data_tx, flag_tx, data_rx, flag_rx, copy_rx):
        s.seed(addr, bytes(32))
    body = literal(10, data_tx) + literal(11, flag_tx)
    body += literal(13, data_rx) + literal(14, flag_rx) + literal(15, copy_rx)
    body += [addi(1, 0, 0x600), CSRS_MSTATUS, addi(12, 0, 32), VSETVLI, VID_V8]
    body += [
        addi(7, 0, 1),
        _vse8(8, 10),
        atomics.amo("amoswap", 0, 7, 11, 8, rl=1).word,
        # Spin on flag_rx with LR.D.aq, then immediately VLE8 data_rx (no fence).
        atomics.lr(20, 14, 8, aq=1).word,
        atomics.branch("beq", 20, 0, -4).word,
        _vle8(9, 13),
        _vse8(9, 15),
        FENCE_RW,
    ]
    await s.start(body)
    for _ in range(400):
        flag_word = await s.dma(flag_tx)
        if (flag_word & 0xFFFF_FFFF) == 1:
            break
    else:
        raise AssertionError("AMOSWAP.D.rl flag never became visible to DMA")
    assert await s.readback(data_tx, 32) == VID
    await s.dma(data_rx, int.from_bytes(DMA, "little"), strobe=(1 << 32) - 1)
    await s.dma(flag_rx, 1, strobe=0xFF)
    await s.finish(8000)
    s.watch = None
    assert await s.readback(copy_rx, 32) == DMA
