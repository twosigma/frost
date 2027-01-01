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

"""Exercise system startup and a short execution interval with seeded state."""

from typing import Any
import os

import cocotb
from cocotb.handle import Immediate
from cocotb.triggers import ClockCycles, ReadOnly, ReadWrite, RisingEdge

from cocotb_tests.cpu_structs import COMMIT_FIELDS
from cocotb_tests.test_real_program import (
    CLK_PERIOD_NS,
    RESET_CYCLES,
    _PackedStruct,
    _load_imem_predecode_model,
    _nic_engine,
    cpu_clock,
    generate_divided_clock,
    prepare_program_start,
    start_clocks,
    start_cpu_clock,
    start_nic_mac_clocks,
    wait_for_power_on_reset,
)

# System cycles allowed from reset release to the second retirement. An RVY
# build first clears the tags of its 256 KiB on-chip memory, 256 rows at one
# per cycle, and the core fetches only after that.
STARTUP_CYCLES = 600


def _write_bank_entry0(bank: Any, value: int) -> None:
    """Write word 0 into a RAM bank, SRAM wrapper, or macro array."""
    if hasattr(bank, "ram"):
        bank.ram[0].value = Immediate(value)
    elif hasattr(bank.u_sram, "gen_array"):
        bank.u_sram.gen_array.memory[0].value = Immediate(value)
    else:
        for column_index, column in enumerate(
            bank.u_sram.gen_macros.gen_row[0].gen_column
        ):
            array = column.gen_macro.u_macro.mem
            width = len(array[0])
            array[0].value = Immediate(
                (value >> (column_index * width)) & ((1 << width) - 1)
            )


def load_startup_loop(dut: Any) -> None:
    """Install the entry self loop after reset; the sweep preloads its banks.

    Covers the SoC platform (``platform.soc``), the RVFI-DII fixture
    (``platform.u_rvfi_dii``, which supplies C.NOP from an empty injected
    stream), and the RVFI-memory fixture (``frost_rvfi_platform`` without
    ``u_rvfi_dii``, which fetches from ``instruction_memory`` with fetch
    metadata enabled).
    """
    platform = dut.cpu_and_memory_subsystem
    has_soc = hasattr(platform, "soc")
    soc = platform.soc if has_soc else platform
    assert int(soc.rst_core.value), "startup loop load requires system reset"
    if not has_soc and hasattr(platform, "u_rvfi_dii"):
        # An empty injected stream supplies C.NOP instructions.
        return
    memory = soc.instruction_memory
    model = _load_imem_predecode_model()
    word = 0x0000006F  # jal x0, 0
    metadata = getattr(memory, "gen_fetch_metadata", None)
    sideband = model.make_sideband(word) if metadata is not None else 0
    packed = {
        "cold": model.pack_cold_data(word),
        "frontend_hot": model.pack_frontend_hot(word),
        "compressed": model.make_fast_replica(word, sideband),
    }
    for parity in ("even", "odd"):
        for name, value in packed.items():
            _write_bank_entry0(getattr(memory, f"u_{parity}_{name}"), value)
        if metadata is not None:
            _write_bank_entry0(getattr(metadata, f"u_{parity}_sideband"), sideband)
            for name, bit in model.SCALAR_REPLICA_BITS:
                getattr(metadata, f"u_{parity}_{name}_bank").u_ram.ram[
                    0
                ].value = Immediate((sideband >> bit) & 1)


@cocotb.test()
async def startup_smoke(dut: Any) -> None:
    """Require reset exit and repeated retirement within STARTUP_CYCLES."""
    control = os.environ.get("FROST_STARTUP_ASSERTION_CONTROL")
    withheld = os.environ.get("FROST_STARTUP_WITHHOLD_ASSERTIONS") == "1"
    if control:
        assert control in ("bridge", "nic_reset"), "unknown assertion control"
        assert cocotb.plusargs.get("frost_startup_assertion_control") == control
    if withheld:
        assert control == "bridge"
        assert cocotb.plusargs.get("frost_startup_withhold_assertions") == "1"
    inputs_zeroed = 0
    for signal in dut:
        if signal._name.startswith("i_"):
            signal.value = Immediate(0)
            inputs_zeroed += 1
    assert inputs_zeroed > 0, "no top-level i_* inputs visible on dut"
    platform = dut.cpu_and_memory_subsystem
    if not hasattr(platform, "soc"):
        if hasattr(platform, "u_rvfi_dii"):
            harness = platform.u_rvfi_dii
            harness.dii_count.value = Immediate(0)
            harness.event_target.value = Immediate(1024)
            harness.hang_limit.value = Immediate(10000)
        else:
            assert hasattr(platform, "instruction_memory"), (
                "non-SoC frost build has neither u_rvfi_dii nor instruction_memory"
            )
    await prepare_program_start(dut)
    dut.i_uart_rx.value = 1
    dut.i_external_interrupt.value = 0
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    cocotb.start_soon(
        generate_divided_clock(
            dut, image_loader=load_startup_loop, arm_assertions=not withheld
        )
    )
    start_nic_mac_clocks(dut, edges_without_delay=True)
    for _ in range(RESET_CYCLES):
        await RisingEdge(dut.i_clk)
    await wait_for_power_on_reset(dut)
    dut.i_rst_n.value = 1
    dut.i_ddr_axi_rst_n.value = 1
    if control:
        await ClockCycles(dut.i_clk, 8)
        await ReadWrite()
        soc = platform.soc if hasattr(platform, "soc") else platform
        nic = _nic_engine(soc.gen_cached_tier.nic)
        target = nic.u_dma_axi if control == "bridge" else nic
        cocotb.log.info("STARTUP_ASSERTION_CONTROL %s", control)
        target.sim_assertion_probe.value = 1
    cpu = platform.cpu.hart.cpu_inst if hasattr(platform, "soc") else platform.cpu_inst
    dii = hasattr(platform, "u_rvfi_dii")
    pcs: list[int] = []

    async def observe_retirement() -> None:
        # Sample on the CPU clock even when the system clock is asynchronous.
        commit = _PackedStruct(cpu.rob_commit, COMMIT_FIELDS, "rob_commit")
        while len(pcs) < 2:
            await RisingEdge(cpu_clock(dut))
            await ReadOnly()
            if int(cpu.i_rst.value):
                continue
            packet = int(cpu.rob_commit.value)
            if not commit.field(packet, "valid"):
                continue
            assert not commit.field(packet, "exception")
            assert commit.field(packet, "is_compressed" if dii else "is_jal")
            pcs.append(commit.field(packet, "pc"))
            if dii and int(cpu.dbg_rob_commit_2_reg_valid.value):
                pcs.append(int(cpu.dbg_rob_commit_2_reg_pc.value))

    progress = cocotb.start_soon(observe_retirement()) if not control else None
    await ClockCycles(dut.i_clk, STARTUP_CYCLES)
    await ReadOnly()
    if progress is not None:
        progress.cancel()
        assert not int(cpu.i_rst.value), "core never left reset"
        assert pcs[:2] == ([0, 2] if dii else [0, 0]), f"startup retirement PCs: {pcs}"
        cocotb.log.info("Startup retirement PCs: %s", pcs[:2])
    if withheld:
        from cocotb_tests.sim_assertions import simulation_assertions_enabled

        assert not simulation_assertions_enabled()
        cocotb.log.info("STARTUP_WITHHELD_ASSERTIONS_PASS")
    cocotb.log.info("STARTUP_SMOKE_PASS")
