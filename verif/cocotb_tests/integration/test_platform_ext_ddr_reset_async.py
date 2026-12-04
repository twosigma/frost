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

"""External coherent DMA burst ownership across reset with a stopped CPU clock."""

from typing import Any

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, RisingEdge

from cocotb_tests.axi.test_soc_ext_plugins import DDR_BASE, PackedExtDmaDriver
from cocotb_tests.integration.test_platform_dma_reset import CPU_PERIOD_PS
from cocotb_tests.integration.test_platform_ext_ddr_reset import _boot
from config import RVY
from encoders.instruction_encode import enc_j

# Streaming misses use way 0. A 4 KiB stride within this four-way 16 KiB
# cache preserves the hashed set, so another line forces dirty bytes to DDR.
OLD = DDR_BASE
NEW = DDR_BASE + 0x1000
CONFLICT = DDR_BASE + 0x2000
WID, RID = 9, 5
# With RVY each reset is followed by clearing the tags of main memory and of the
# block RAM, and the first fetch waits for the latter.
TIMEOUT_US = 120 if RVY else 30
BOOT_CYCLES = 4400 if RVY else 400
OLD_BEAT = bytes(range(32))
HELD = bytes([0x73]) * 32
FRESH = [bytes(range(64, 96)), bytes(range(128, 160))]
MASKS = [0xFFFFFFFF, 0xFFFF0000]
FIELDS = {
    "aw": ("id", "addr", "len", "size", "burst"),
    "w": ("data", "strb", "last"),
    "b": ("id", "resp"),
    "ar": ("id", "addr", "len", "size", "burst"),
    "r": ("id", "data", "resp", "last"),
}
Trace = dict[str, list[tuple[int, ...]]]


async def _monitor(
    clk: Any, rst: Any, tier: Any, prefix: str, epochs: list[Trace]
) -> None:
    """Record each channel at its receiving edge, starting a new trace on reset."""

    def pin(name: str) -> int:
        return int(getattr(tier, prefix + name).value)

    while True:
        await RisingEdge(clk)
        if int(rst.value):
            if len(epochs) == 1:
                epochs.append({ch: [] for ch in FIELDS})
            continue
        trace = epochs[-1]
        for ch, fields in FIELDS.items():
            if pin(ch + "valid") and pin(ch + "ready"):
                if ch == "b":
                    assert trace["aw"] and trace["w"] and trace["w"][-1][-1], (
                        "B before AW/WLAST"
                    )
                if ch == "r":
                    assert len(trace["ar"]) > sum(beat[-1] for beat in trace["r"]), (
                        "R without AR"
                    )
                trace[ch].append(tuple(pin(ch + field) for field in fields))


async def _send(dma: PackedExtDmaDriver, ch: str, *values: int) -> None:
    """Offer one channel transfer on port zero, leaving R and B stalled."""
    await FallingEdge(dma.dut.i_clk)
    for field, value in zip(FIELDS[ch], values, strict=True):
        dma.set_lane("i_ext_dma_" + ch + field, 0, value)
    dma.set_lane("i_ext_dma_" + ch + "valid", 0, 1)
    for _ in range(100):
        await RisingEdge(dma.dut.i_clk)
        if dma.get_lane("o_ext_dma_" + ch + "ready", 0, 1):
            await FallingEdge(dma.dut.i_clk)
            dma.set_lane("i_ext_dma_" + ch + "valid", 0, 0)
            return
    raise AssertionError(f"Unaccepted {ch} before reset")


@cocotb.test(timeout_time=TIMEOUT_US, timeout_unit="us")
@cocotb.parametrize(evict=[False, True])
async def partial_write_and_held_read(dut: Any, evict: bool) -> None:
    """Reuse both IDs after an incomplete burst, with and without a prior writeback."""
    cpu_clock = Clock(dut.i_cpu_clk, CPU_PERIOD_PS, unit="ps")
    initial = {i: 0xA6 for i in range(64)}
    initial.update({0x1000 + i: 0xCC for i in range(64)})
    initial.update(enumerate(HELD, 0x2000))
    ram = await _boot(dut, [enc_j(0, 0)], initial, cpu_clock=cpu_clock)
    dma = PackedExtDmaDriver(dut)
    tier = dut.soc.gen_cached_tier
    bridge = tier.dma_bridge
    cdc = tier.gen_dma_cdc.dma_cdc
    src: list[Trace] = [{ch: [] for ch in FIELDS}]
    dst: list[Trace] = [{ch: [] for ch in FIELDS}]
    soc_task = cocotb.start_soon(_monitor(dut.i_clk, cdc.i_src_rst, tier, "dn_", src))
    cpu_task = cocotb.start_soon(
        _monitor(dut.i_cpu_clk, cdc.i_dst_rst, tier, "cdc_dn_", dst)
    )

    async def hold_read() -> None:
        await _send(dma, "ar", RID, CONFLICT, 0, 5, 1)
        for _ in range(400):
            await RisingEdge(dut.i_clk)
            if int(dut.o_ext_dma_rvalid.value) == 1:
                return
        raise AssertionError("No external read response to hold")

    if not evict:
        await hold_read()
    await _send(dma, "aw", WID, OLD, 1, 5, 1)
    await _send(dma, "w", int.from_bytes(OLD_BEAT, "little"), 0xFFFFFFFF, 0)
    for _ in range(400):
        await RisingEdge(dut.i_cpu_clk)
        if dst[0]["w"] and int(bridge.w_pend_q.value):
            break
    else:
        raise AssertionError("First W beat did not cross into an open burst")

    if evict:
        # Wait for the first line's release before the conflicting read.
        for _ in range(400):
            await RisingEdge(dut.i_cpu_clk)
            if int(bridge.i_line_resp_valid.value):
                break
        else:
            raise AssertionError("No line response for the first W")
        await hold_read()
        for _ in range(400):
            await RisingEdge(dut.i_clk)
            if ram.writes and ram.mem[0] == OLD_BEAT[0]:
                break
        else:
            raise AssertionError("Expected the dirty old beat in DDR")

    old_image = (OLD_BEAT if evict else bytes([0xA6]) * 32) + bytes([0xA6]) * 32
    initial.update(enumerate(old_image))
    assert ram.mem == initial
    assert int(bridge.w_pend_q.value) == 1
    for _ in range(2):
        await RisingEdge(dut.i_clk)
        assert int(dut.o_ext_dma_rvalid.value) == 1 and not int(
            dut.i_ext_dma_rready.value
        )
        assert dma.get_lane("o_ext_dma_rid", 0, dma.id_bits) == RID
        assert dma.get_lane("o_ext_dma_rresp", 0, 2) == 0
        assert dma.get_lane("o_ext_dma_rlast", 0, 1) == 1
        assert dma.get_lane("o_ext_dma_rdata", 0, 256) == int.from_bytes(HELD, "little")
        assert not int(dut.o_ext_dma_bvalid.value)

    await FallingEdge(dut.i_cpu_clk)
    cpu_clock.stop()
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst.value = 0
    # With two-stage samplers and registered resets, wait for rst_core to assert
    # on i_clk; the stopped CPU clock cannot clock its own registered reset yet.
    for _ in range(4):
        await RisingEdge(dut.i_clk)
        if int(cdc.i_src_rst.value):
            break
    else:
        raise AssertionError("SoC reset did not assert within 4 SoC edges")
    for _ in range(6):
        await RisingEdge(dut.i_clk)
        assert int(cdc.i_src_rst.value)
        assert int(bridge.w_pend_q.value) == 1
    await FallingEdge(dut.i_clk)
    assert not int(dut.o_ext_dma_rvalid.value) and not int(dut.o_ext_dma_bvalid.value)
    cpu_clock.start(start_high=False)
    for _ in range(16):
        await RisingEdge(dut.i_cpu_clk)
        if int(cdc.i_dst_rst.value):
            break
    else:
        raise AssertionError("CPU reset did not assert after CPU clock resumed")
    for _ in range(32):
        await RisingEdge(dut.i_clk)
        if not int(cdc.i_src_rst.value) and not int(cdc.i_dst_rst.value):
            break
    else:
        raise AssertionError("Paired resets did not release")
    assert not int(bridge.w_pend_q.value)
    assert not int(dut.o_ext_dma_rvalid.value) and not int(dut.o_ext_dma_bvalid.value)
    await dma.write_burst(0, WID, NEW, FRESH, MASKS, cache=0)
    new_image = FRESH[0] + bytes([0xCC]) * 16 + FRESH[1][16:]
    assert await dma.read_burst(0, RID, NEW, 2) == new_image
    assert await dma.read_burst(0, RID, OLD, 2) == old_image
    initial.update(enumerate(new_image, 0x1000))
    await ClockCycles(dut.i_clk, 64)
    soc_task.cancel()
    cpu_task.cancel()
    assert not ram.violations, ram.violations
    assert [addr for _, addr, *_ in ram.writes] == ([0] if evict else []) + [0x1000]
    assert ram.mem == initial
    assert not int(dut.o_ext_dma_rvalid.value) and not int(dut.o_ext_dma_bvalid.value)

    # The mux prepends port 3 (external lane zero) to each four-bit ID.
    wid, rid = (3 << dma.id_bits) | WID, (3 << dma.id_bits) | RID
    old: Trace = {
        "aw": [(wid, OLD, 1, 5, 1)],
        "w": [(int.from_bytes(OLD_BEAT, "little"), 0xFFFFFFFF, 0)],
        "b": [],
        "ar": [(rid, CONFLICT, 0, 5, 1)],
        "r": [(rid, int.from_bytes(HELD, "little"), 0, 1)],
    }
    fresh: Trace = {
        "aw": [(wid, NEW, 1, 5, 1)],
        "w": [
            (int.from_bytes(data, "little"), MASKS[n], n)
            for n, data in enumerate(FRESH)
        ],
        "b": [(wid, 0)],
        "ar": [(rid, addr, 1, 5, 1) for addr in (NEW, OLD)],
        "r": [
            (rid, int.from_bytes(data[i : i + 32], "little"), 0, int(i == 32))
            for data in (new_image, old_image)
            for i in (0, 32)
        ],
    }
    assert src == [old, fresh]
    assert dst == [old, fresh]
    dut._log.info(
        "Both CDC sides matched WID=%d RID=%d, DDR writebacks=%s", WID, RID, ram.writes
    )


@cocotb.test(timeout_time=TIMEOUT_US, timeout_unit="us")
async def imsic_store_during_soc_cpu_rst_release(dut: Any) -> None:
    """Clear imsic_sel_q during soc_cpu_rst release without tripping assertions."""
    cpu_clock = Clock(dut.i_cpu_clk, CPU_PERIOD_PS, unit="ps")
    await _boot(dut, [enc_j(0, 0)], {}, cpu_clock=cpu_clock)
    soc = dut.soc
    assert not int(soc.rst_core.value)
    assert not int(soc.soc_cpu_rst.value)
    # Trigger a real fabric/core reset and wait until soc_cpu_rst asserts.
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst.value = 1
    for _ in range(8):
        await RisingEdge(dut.i_clk)
        if int(soc.soc_cpu_rst.value):
            break
    else:
        raise AssertionError("soc_cpu_rst did not assert after i_ddr_axi_rst")
    # Present a real matching IMSIC address (0x4800_0000) through the registered
    # local lane plus word write enable while soc_cpu_rst is asserted; imsic_sel_q
    # must stay 0 across the sampling edge (removing the guard latches 1).
    await FallingEdge(dut.i_clk)
    soc.local_state_q.value = 1
    soc.local_addr.value = 0x48000000
    soc.local_dword_q.value = 0
    soc.data_memory_byte_write_enable_registered.value = 0x0F
    await RisingEdge(dut.i_clk)
    assert int(soc.soc_cpu_rst.value) == 1
    assert int(soc.data_memory_address.value) == 0x48000000
    await FallingEdge(dut.i_clk)
    assert int(soc.soc_cpu_rst.value) == 1
    assert int(soc.imsic_sel_q.value) == 0, (
        "imsic_sel_q latched 0x4800_0000 while soc_cpu_rst was asserted"
    )
    assert int(soc.imsic_cpu_write.value) == 0, (
        "imsic_cpu_write fired while soc_cpu_rst was asserted"
    )
    dut.i_ddr_axi_rst.value = 0
    for _ in range(40):
        await RisingEdge(dut.i_clk)
        if not int(soc.soc_cpu_rst.value) and not int(soc.rst_core.value):
            break
    else:
        raise AssertionError("soc_cpu_rst did not release after i_ddr_axi_rst cleared")
    await ClockCycles(dut.i_clk, 6)


@cocotb.test(timeout_time=TIMEOUT_US, timeout_unit="us")
async def ddr_pulse_overlaps_acked_core_reset_clock_swap(dut: Any) -> None:
    """Hold CPU owner reset whenever CPU AXI reset is held during a clock swap."""
    soc_clock = Clock(dut.i_clk, 10, unit="ns")
    cpu_clock = Clock(dut.i_cpu_clk, CPU_PERIOD_PS, unit="ps")
    await _boot(dut, [enc_j(0, 0)], {}, soc_clock=soc_clock, cpu_clock=cpu_clock)
    soc = dut.soc
    instret = dut.cpu.hart.cpu_inst.csr_file_inst.instret_counter

    # 1. Assert core-only i_rst long enough to acknowledge both core holds,
    #    confirming the AXI fabric resets stay low (no extra memory reset).
    await FallingEdge(dut.i_clk)
    dut.i_rst.value = 1
    for _ in range(30):
        await RisingEdge(dut.i_clk)
        if (
            int(soc.rst_core.value)
            and int(soc.o_cpu_rst.value)
            and not int(soc.reset_hold_soc.value)
            and not int(soc.gen_clock_resets.reset_hold_cpu.value)
            and int(soc.gen_clock_resets.core_hold_soc.src_rst_prev_q.value)
            and int(soc.gen_clock_resets.core_hold_cpu.src_rst_prev_q.value)
        ):
            break
    else:
        raise AssertionError("Core-only reset holds did not finish acknowledging")
    assert not int(soc.soc_axi_rst.value) and not int(soc.o_cpu_axi_rst.value), (
        "Core-only reset must not assert AXI fabric resets"
    )

    # 2. Park CPU, pulse independent DDR transport reset, drop both inputs,
    #    and clock SoC until both local chains drain and SoC fabric hold engages.
    await FallingEdge(dut.i_cpu_clk)
    cpu_clock.stop()
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst.value = 1
    await FallingEdge(dut.i_clk)
    dut.i_ddr_axi_rst.value = 0
    dut.i_rst.value = 0
    for _ in range(16):
        await RisingEdge(dut.i_clk)
        assert not int(soc.soc_axi_rst.value) or int(soc.rst_core.value)
    assert int(soc.soc_axi_rst.value) and int(soc.rst_core.value)

    # 3. Park SoC and resume CPU past edge C8: o_cpu_axi_rst => o_cpu_rst must
    #    hold on every single edge (including o_cpu_rst_next) while SoC is parked.
    await FallingEdge(dut.i_clk)
    soc_clock.stop()
    cpu_clock.start(start_high=False)
    saw_fabric_hold = False
    for edge in range(1, 18):
        await RisingEdge(dut.i_cpu_clk)
        dut._log.info(
            "C%d axi=%d cpu=%d next=%d fhold=%d fab_sync=%d",
            edge,
            int(soc.o_cpu_axi_rst.value),
            int(soc.o_cpu_rst.value),
            int(soc.o_cpu_rst_next.value),
            int(soc.gen_clock_resets.fabric_hold_cpu.value),
            int(soc.gen_clock_resets.fab_cpu_sync_q.value),
        )
        assert not int(soc.o_cpu_axi_rst.value) or int(soc.o_cpu_rst.value), (
            f"o_cpu_rst dropped while o_cpu_axi_rst held at CPU edge {edge}"
        )
        assert not int(soc.o_cpu_axi_rst.value) or int(soc.o_cpu_rst_next.value), (
            f"o_cpu_rst_next dropped while o_cpu_axi_rst held at CPU edge {edge}"
        )
        if int(soc.gen_clock_resets.fabric_hold_cpu.value):
            saw_fabric_hold = True
    assert saw_fabric_hold, "Expected fabric_hold_cpu to assert while SoC was parked"
    assert int(soc.o_cpu_axi_rst.value) and int(soc.o_cpu_rst.value)

    # 4. Resume SoC, wait for clean paired release, and require the loaded loop to
    #    retire. mcycle advances even when the first fetch is lost, so only the
    #    retirement count shows that the core booted.
    assert int(instret.value) == 0, "Core reset did not clear the retirement count"
    soc_clock.start(start_high=False)
    for _ in range(40):
        await RisingEdge(dut.i_clk)
        assert not int(soc.soc_axi_rst.value) or int(soc.rst_core.value)
        if (
            not int(soc.soc_axi_rst.value)
            and not int(soc.o_cpu_axi_rst.value)
            and not int(soc.rst_core.value)
            and not int(soc.o_cpu_rst.value)
        ):
            break
    else:
        raise AssertionError("Resets did not release after SoC clock resumed")
    for boot_cycles in range(1, BOOT_CYCLES + 1):
        await RisingEdge(dut.i_cpu_clk)
        if int(instret.value) > 0:
            break
    else:
        raise AssertionError(
            "No instruction retired after resumption (lost boot fetch)"
        )
    dut._log.info("First retirement %d CPU cycles after release", boot_cycles)
