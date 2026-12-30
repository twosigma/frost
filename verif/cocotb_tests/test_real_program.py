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

"""Run complete programs on the simulated CPU and memories.

Programs print <<PASS>> after their last check. A <<FAIL>> through the
post-marker drain fails the run. The same drain follows hello_world's
"Hello, world!" greeting. memerr_test and ecc_scrub_test require a fatal
writeback stop. CoreMark runs one iteration and must validate its reference
CRCs. Its cycle measurement ends at the marker.
The periodic greeting check requires two greetings and the intervening cycle
report. Both ns16550 tests compare fixed serial transcripts.
The MRET drain and machine timer programs must match a per-boot retirement trace.
The PTW, CSR drain and resident-set programs also require per-boot hardware
events. The MMU reach benchmark must report all 37 calibrated timing rows.
The store-stream benchmark fails on a second banner within one boot.
Each application runs twice by default, with reset between runs.
The cpu_top group drives short programs and checks individual fetch responses
and trap saves through the standalone hart and memory fabric.

FROST_RVA23_SUITE selects the U execution signature and retirement checker.
FROST_RVA23_COUNTER_TRAPS=1 selects the DDR companion for rva23_priv_test.
On <<SIGNATURE>> the host checks the complete BRAM record before passing.

FROST_UART_LINE_CHECK=1 also compares serial TX bytes with CPU UART writes.
For uart_burst both streams must equal the complete 23-byte message, including
the final newline, with no trailing bytes. Registry entries can lower
CLK_FREQ_HZ to shorten the simulated bit time.
FROST_NATIVE_CAPTURE selects a fresh directory for Run 1 CPU writes and
counters used by native parity.

FROST_PRIV_STATE=1 adds the X3 DDR privilege companion to rva23_priv_test.
Its BRAM observations must match the independent checks in priv_state.py.
"""

import difflib
import functools
import importlib.util
import json
import os
import random
from pathlib import Path
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Coroutine
import cocotb
from cocotb.clock import Clock
from cocotb.handle import Force, Immediate, Release
from cocotb.triggers import (
    ClockCycles,
    FallingEdge,
    ReadOnly,
    ReadWrite,
    RisingEdge,
    Timer,
)
from cocotb.types import LogicArray
from cocotb.utils import get_sim_time
from typing import Any, TextIO

from config import XLEN
from native_result import (
    CAPTURE_SUMMARY,
    CAPTURE_UART,
    COREMARK_CHECK_CYCLES,
    HELLO_LINE,
    image_hash,
)
from real_program_limits import real_program_cycle_limit, real_program_runs
from sw.apps.coremark_report import parse_coremark_simulation_reports
from cocotb_tests.mmu.program_watch import WATCHES as MMU_WATCHES
from cocotb_tests.calibration_trace import CalibrationTrace
from cocotb_tests.capture_service import CaptureServiceMonitor
from cocotb_tests.cpu_structs import (
    COMMIT_FIELDS,
    FROM_EX_FIELDS,
    ID_TO_EX_FIELDS,
    IF_TO_PD_FIELDS,
    PD_TO_ID_FIELDS,
    ROB_ALLOC_REQ_FIELDS,
)

CLK_PERIOD_NS = 3
UART_BAUD_RATE = 115200
UART_DATA_BITS = 8
CHECKPOINT_TRACE_WIDTH = 12
UART_CLK_FREQ_HZ_DEFAULT = 322_265_625
UART_RX_DATA_MMIO_ADDR = 0x4000_0004
UART_RX_STATUS_MMIO_ADDR = 0x4000_0024
# mcause bit XLEN-1 marks an interrupt.
MCAUSE_INTERRUPT_BIT = 1 << (XLEN - 1)
# High in the cycle a mispredicted branch retires at the ROB head and starts
# commit-time recovery; a branch that early recovery already redirected at
# execute does not raise it.
COMMIT_MISPREDICTION_PATH = (
    "cpu_and_memory_subsystem.cpu.hart.cpu_inst.misprediction_flush_controller_inst."
    "commit_is_misprediction"
)

# Success/failure markers that programs print
COUNTER_TRAPS_MARKER = "<<SIGNATURE>>"
PASS_MARKER = "<<PASS>>"
FAIL_MARKER = "<<FAIL>>"
STORE_STREAM_BANNER = "=== store-stream benchmark ==="
# Count program cycles through the marker and continue sampling UART during the drain.
UART_DRAIN_CYCLES = 10_000
MRET_PROGRAMS = {"mret_drain_deadlock", "mtimer_stress"}
# Programs that end in a fatal writeback stop, and the line whose one failed
# writeback must stop the CPU.
FATAL_WRITEBACK_LINES = {"memerr_test": 0x82000000, "ecc_scrub_test": 0x80000000}

HELLO_WORLD_FIRST_GREETING = "[     0 s] Frost: Hello, world!\r\n"
HELLO_WORLD_SECOND_GREETING = "[     1 s] Frost: Hello, world!\r\n"
UART_TRANSCRIPTS = {
    "ns16550_irq_console_test": (
        b"irq-console: the quick brown fox jumps over the lazy dog\r\n\r\n<<PASS>>\r\n"
    ),
    "ns16550_test": b"[ns16550 face: TX path OK]\r\n\r\n<<PASS>>\r\n",
    "uart_burst": b"ABC0123456789\n<<PASS>>\n",
}

_OBJDUMP_RE = re.compile(r"^\s*([0-9a-f]+):\s+([0-9a-f ]+)\s+\s*.*$")


def _load_symbol_machine_code(
    symbol_name: str, app_name: str | None = None
) -> dict[int, tuple[int, int]]:
    """Load raw instruction words for a symbol from the compiled app objdump."""
    sw_s_path: Path | None = None

    sw_mem_path = Path("sw.mem")
    if sw_mem_path.is_symlink():
        sw_s_candidate = sw_mem_path.resolve().with_name("sw.S")
        if sw_s_candidate.exists():
            sw_s_path = sw_s_candidate

    if sw_s_path is None and app_name is not None:
        repo_root = Path(__file__).resolve().parents[2]
        sw_s_candidate = repo_root / "sw" / "apps" / app_name / "sw.S"
        if sw_s_candidate.exists():
            sw_s_path = sw_s_candidate

    if sw_s_path is None:
        return {}

    expected: dict[int, tuple[int, int]] = {}
    inside_symbol = False
    with sw_s_path.open() as sw_s_file:
        for line in sw_s_file:
            if f"<{symbol_name}>:" in line:
                inside_symbol = True
                continue
            if inside_symbol and re.match(r"^[0-9a-f]+ <.*>:$", line):
                break
            if not inside_symbol:
                continue
            match = _OBJDUMP_RE.match(line)
            if match is None:
                continue
            addr = int(match.group(1), 16)
            insn_hex = match.group(2).replace(" ", "")
            if len(insn_hex) not in {4, 8}:
                continue
            expected[addr] = (int(insn_hex, 16), 16 if len(insn_hex) == 4 else 32)

    return expected


def _load_symbol_ranges(
    symbol_names: list[str], app_name: str | None = None
) -> dict[str, tuple[int, int]]:
    """Load half-open [start, end) address ranges for symbols from sw.S."""
    sw_s_path: Path | None = None

    sw_mem_path = Path("sw.mem")
    if sw_mem_path.is_symlink():
        sw_s_candidate = sw_mem_path.resolve().with_name("sw.S")
        if sw_s_candidate.exists():
            sw_s_path = sw_s_candidate

    if sw_s_path is None and app_name is not None:
        repo_root = Path(__file__).resolve().parents[2]
        sw_s_candidate = repo_root / "sw" / "apps" / app_name / "sw.S"
        if sw_s_candidate.exists():
            sw_s_path = sw_s_candidate

    if sw_s_path is None:
        return {}

    wanted = set(symbol_names)
    symbol_starts: dict[str, int] = {}
    ordered_symbols: list[tuple[str, int]] = []
    symbol_header_re = re.compile(r"^([0-9a-f]+) <([^>]+)>:$")

    with sw_s_path.open() as sw_s_file:
        for line in sw_s_file:
            match = symbol_header_re.match(line.strip())
            if match is None:
                continue
            symbol_addr = int(match.group(1), 16)
            symbol_name = match.group(2)
            ordered_symbols.append((symbol_name, symbol_addr))
            if symbol_name in wanted:
                symbol_starts[symbol_name] = symbol_addr

    symbol_ranges: dict[str, tuple[int, int]] = {}
    for idx, (symbol_name, symbol_addr) in enumerate(ordered_symbols):
        if symbol_name not in wanted:
            continue
        end_addr = 0xFFFF_FFFF
        if idx + 1 < len(ordered_symbols):
            end_addr = ordered_symbols[idx + 1][1]
        symbol_ranges[symbol_name] = (symbol_addr, end_addr)

    return symbol_ranges


def program_elf_path(app_name: str) -> Path:
    """Return sw.elf next to the linked sw.mem image, falling back to sw/apps."""
    sw_mem_path = Path("sw.mem")
    if sw_mem_path.is_symlink():
        return sw_mem_path.resolve().with_name("sw.elf")
    return Path(__file__).resolve().parents[2] / "sw" / "apps" / app_name / "sw.elf"


def _load_symbol_address(symbol_name: str, app_name: str | None = None) -> int | None:
    """Return the byte address of symbol_name from sw.elf, or None if absent."""
    elf_path: Path | None = None

    sw_mem_path = Path("sw.mem")
    if sw_mem_path.is_symlink():
        candidate = sw_mem_path.resolve().with_name("sw.elf")
        if candidate.exists():
            elf_path = candidate

    if elf_path is None and app_name is not None:
        repo_root = Path(__file__).resolve().parents[2]
        candidate = repo_root / "sw" / "apps" / app_name / "sw.elf"
        if candidate.exists():
            elf_path = candidate

    if elf_path is None:
        return None

    nm = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "nm"
    try:
        symbols = subprocess.check_output([nm, str(elf_path)], text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(rf"^([0-9a-f]+)\s+\S\s+{re.escape(symbol_name)}$", symbols, re.M)
    return int(match.group(1), 16) if match else None


_VEC_MEM_DDR_CASE_LOG_ADDR = 0x00018000


def _first_fail_line(uart_output: str) -> str | None:
    """Return the first diagnostic FAIL line from UART output, excluding <<FAIL>>."""
    for raw_line in uart_output.splitlines():
        line = raw_line.strip()
        if line == "FAIL" or line.startswith("FAIL "):
            return line
    return None


def _format_vec_mem_case_footer(insn: int, case_num: int, uart_output: str = "") -> str:
    """Format the diagnostic footer for vec_mem_reserved_forms_test failures."""
    base = f"last recorded case: encoding 0x{insn:08x} (case {case_num})"
    first_fail = _first_fail_line(uart_output)
    if first_fail is not None:
        return f"{base}; first FAIL line: {first_fail}"
    return f"{base}; no FAIL line printed"


def _format_vec_mem_active_case(
    dut: Any, app_name: str | None, uart_output: str = ""
) -> str | None:
    """Format the last recorded case and first FAIL line for vec_mem_reserved_forms_test."""
    if app_name != "vec_mem_reserved_forms_test":
        return None
    addr = _load_symbol_address("vec_mem_active_case", app_name)
    if addr is None:
        return None
    bram_addr = addr if addr < 0x40000 else _VEC_MEM_DDR_CASE_LOG_ADDR
    insn, case_num = read_low_bram_words(dut, bram_addr, 2)
    return _format_vec_mem_case_footer(insn, case_num, uart_output)


def start_clocks(signals: tuple[Any, ...], period_ps: int) -> None:
    """Drive 50% clocks that rise together at the call time and every period.

    cocotb's own clocks deposit their edges, and Verilator applies a deposit
    only after the evaluation that opens the time step, which sees unchanged
    inputs. These clocks write every edge after the first without delay, so
    the step's first evaluation takes the edge and each edge costs one
    evaluation less. Edge callbacks still read the values from before the
    edge, and the deposits they make still apply after it. The first edge is
    a deposit, so that edge triggers awaited before its evaluation see it.

    The simulation is the same as with cocotb's clocks while no combinational
    logic reads the simulation time or a sampled value, which the dropped
    evaluation would update, and while no timer callback at an edge time
    reads a clock or deposits: it now sees the edge already written, and its
    deposit applies after the edge instead of with it. A test that can end in
    an edge callback runs under takes_last_edge, so that the model takes that
    edge before the simulation stops.
    """
    for signal in signals:
        signal.value = 1
    cocotb.start_soon(_write_edges_without_delay(signals, period_ps))


async def _write_edges_without_delay(signals: tuple[Any, ...], period_ps: int) -> None:
    """From the first falling edge, drive the clocks with undelayed C++ clocks."""
    await Timer(period_ps // 2, "ps")
    for signal in signals:
        Clock(signal, period_ps, "ps", impl="gpi", set_action=Immediate).start(
            start_high=False
        )


def cpu_clock(dut: Any) -> Any:
    """CPU clock advances architectural state."""
    return dut.i_cpu_clk if os.environ.get("FROST_CPU_PERIOD_PS") else dut.i_clk


def start_cpu_clock(dut: Any) -> None:
    """CPU clock starts with a configured period and phase."""
    raw = os.environ.get("FROST_CPU_PERIOD_PS")
    if not raw:
        return
    period = int(raw)
    phase = int(os.environ.get("FROST_CPU_PHASE_PS", "700"))
    if period < 2 or phase < 0:
        raise ValueError("CPU clock needs period >= 2 ps and phase >= 0 ps")
    dut.i_cpu_clk.value = 0

    async def start() -> None:
        if phase:
            await Timer(phase, unit="ps")
        start_clocks((dut.i_cpu_clk,), period)

    cocotb.start_soon(start())


def configure_branch_prediction(dut: Any) -> None:
    """Apply the requested branch-prediction setting before boot."""
    if hasattr(dut, "i_disable_branch_prediction"):
        dut.i_disable_branch_prediction.value = int(
            os.environ.get("FROST_DISABLE_BRANCH_PREDICTION", "0")
        )


def takes_last_edge(
    test: Callable[[Any], Coroutine[Any, Any, None]],
) -> Callable[[Any], Coroutine[Any, Any, None]]:
    """Run a test that uses start_clocks until the model has taken its last edge.

    A test that returns or raises in an edge callback would otherwise stop the
    simulation before the model takes that edge. A failure in a task that the
    test started still ends the simulation at once.
    """

    @functools.wraps(test)
    async def run(dut: Any) -> None:
        try:
            await test(dut)
        except Exception:
            await ReadOnly()
            raise
        await ReadOnly()

    return run


async def _assert_power_on_reset(dut: Any, core_clock: Any) -> None:
    """Assert cold reset after HDL initialization and clock its CPU consumers."""
    await ReadWrite()
    dut.i_power_on_rst.value = 1
    for _ in range(4):
        await RisingEdge(core_clock)


async def _release_power_on_reset(dut: Any, cpu_reset: Any) -> None:
    """Release cold reset after the CPU has sampled its request."""
    await cpu_reset
    await ReadWrite()
    dut.i_power_on_rst.value = 0


async def _arm_simulation_assertions(cpu_reset: Any, enabled: bool = True) -> None:
    """Wait for the driven CPU reset as well as the system reset interval."""
    from cocotb_tests.sim_assertions import (
        enable_simulation_assertions,
        simulation_assertions_enabled,
    )

    await cpu_reset
    await Timer(1, unit="ps")
    if enabled:
        enable_simulation_assertions()
    else:
        assert not simulation_assertions_enabled()
        cocotb.log.info("Simulation assertions deliberately withheld after reset")


async def wait_for_power_on_reset(dut: Any) -> None:
    """Wait for cold reset and require every NIC response checker to see it."""
    while int(dut.i_power_on_rst.value):
        await RisingEdge(dut.i_clk)
    for seen in _nic_reset_history(dut):
        assert int(seen.value), "NIC response checker did not observe reset"


def _program_soc(dut: Any) -> Any:
    """Locate the production SoC or the direct trace-injection platform."""
    platform = getattr(dut, "cpu_and_memory_subsystem", None)
    return getattr(platform, "soc", platform)


def _nic_engine(nic: Any) -> Any:
    """Return the NIC engine directly or inside a nic_top wrapper."""
    return getattr(nic, "u_engine", nic)


def _nic_reset_history(dut: Any) -> tuple[Any, ...]:
    """Return checker history without changing its reset evidence."""
    soc = _program_soc(dut)
    selective = os.environ.get("FROST_SELECTIVE_VISIBILITY") == "1"
    extra_args = os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "")
    if selective:
        cached_overrides = re.findall(r"-GENABLE_CACHED_TIER=(\d+)", extra_args)
        cached_enabled = (
            int(cached_overrides[-1]) != 0
            if cached_overrides
            else os.environ.get("ENABLE_CACHED_TIER", "1") != "0"
        )
        if not cached_enabled:
            return ()
        tier = soc.gen_cached_tier
    else:
        if not hasattr(soc, "gen_cached_tier"):
            return ()
        tier = soc.gen_cached_tier
    fronts = [_nic_engine(tier.nic).u_front]
    eth1g_overrides = re.findall(r"-GENABLE_1G_ETH=(\d+)", extra_args)
    eth1g_required = (
        selective
        and bool(eth1g_overrides and int(eth1g_overrides[-1]) != 0)
        and hasattr(dut.cpu_and_memory_subsystem, "soc")
    )
    if eth1g_required or hasattr(tier, "gen_nic_1g"):
        fronts.append(_nic_engine(tier.gen_nic_1g.nic_1g).u_front)
    return tuple(front.reset_seen_q for front in fronts)


def _write_instruction_bank(bank: Any, words: list[int]) -> None:
    """Load a packed instruction bank through its simulation array or SRAM tiles."""
    if hasattr(bank, "ram"):
        bank.ram.value = Immediate(words)
    elif hasattr(bank.u_sram, "gen_array"):
        bank.u_sram.gen_array.memory.value = Immediate(words)
    else:
        for row_index, row in enumerate(bank.u_sram.gen_macros.gen_row):
            for column_index, column in enumerate(row.gen_column):
                array = column.gen_macro.u_macro.mem
                width = len(array[0])
                mask = (1 << width) - 1
                start = row_index * len(array)
                array.value = Immediate(
                    [
                        (word >> (column_index * width)) & mask
                        for word in words[start : start + len(array)]
                    ]
                )


def _load_instruction_image(memory: Any) -> None:
    """Load instruction banks while programming writes are idle."""
    assert not int(memory.i_port_a_write_enable.value)
    assert not int(memory.port_a_write_even.value)
    assert not int(memory.port_a_write_odd.value)
    model = _load_imem_predecode_model()
    words = model.parse_verilog_hex(Path("sw.mem"))
    banks = model.split_words(
        words,
        1 << int(memory.ADDR_WIDTH.value),
        1 << int(memory.INIT_ADDR_WIDTH.value),
    )
    metadata = getattr(memory, "gen_fetch_metadata", None)
    sidebands = {}
    if metadata is not None:
        sidebands = {
            word: model.make_sideband(word) for bank in banks for word in set(bank)
        }
    for parity, bank_words in zip(("even", "odd"), banks):
        packed = {
            "cold": [model.pack_cold_data(word) for word in bank_words],
            "frontend_hot": [model.pack_frontend_hot(word) for word in bank_words],
            "compressed": [
                model.make_fast_replica(word, sidebands.get(word, 0))
                for word in bank_words
            ],
        }
        for name, values in packed.items():
            _write_instruction_bank(getattr(memory, f"u_{parity}_{name}"), values)
        if metadata is not None:
            _write_instruction_bank(
                getattr(metadata, f"u_{parity}_sideband"),
                [sidebands[word] for word in bank_words],
            )
            for name, bit in model.SCALAR_REPLICA_BITS:
                array = getattr(metadata, f"u_{parity}_{name}_bank").u_ram.ram
                array.value = Immediate(
                    [(sidebands[word] >> bit) & 1 for word in bank_words[: len(array)]]
                )


def load_program_images(dut: Any) -> None:
    """Load program images once the memory controllers have completed cold reset."""
    platform = getattr(dut, "cpu_and_memory_subsystem", dut)
    soc = platform.soc if hasattr(platform, "soc") else platform
    if hasattr(dut, "i_rst"):
        system_reset = dut.i_rst
    elif os.environ.get("FROST_CPU_PERIOD_PS"):
        system_reset = dut.async_soc_reset
    else:
        system_reset = dut.reset_synchronized
    assert int(system_reset.value), "program image load requires system reset"
    assert int(soc.rst_core.value), "program image load requires core reset"
    assert int(soc.rst_div4.value), "program image load requires programming reset"
    # TestRIG fetches instructions from its injected stream.
    if hasattr(platform, "soc") or not hasattr(platform, "u_rvfi_dii"):
        _load_instruction_image(soc.instruction_memory)
    memory = soc.data_memory
    if hasattr(memory, "u_sram"):
        memory = memory.u_sram
    memory.sim_load_image.value = 1
    extra_args = os.environ.get("FROST_VERILATOR_EXTRA_ARGS", "")
    ddr_overrides = re.findall(r"-GUSE_BEHAVIORAL_DDR=(\d+)", extra_args)
    behavioral_ddr_enabled = (
        int(ddr_overrides[-1]) != 0
        if ddr_overrides
        else os.environ.get("USE_BEHAVIORAL_DDR", "1") != "0"
    )
    cached_overrides = re.findall(r"-GENABLE_CACHED_TIER=(\d+)", extra_args)
    cached_enabled = (
        int(cached_overrides[-1]) != 0
        if cached_overrides
        else os.environ.get("ENABLE_CACHED_TIER", "1") != "0"
    )
    is_rvfi = hasattr(platform, "u_rvfi_dii") and not hasattr(platform, "soc")
    if (
        behavioral_ddr_enabled
        and (cached_enabled or not is_rvfi)
        and Path("sw_ddr.mem").is_file()
    ):
        model = (
            soc.gen_behavioral_ddr.ddr_model
            if hasattr(soc, "gen_behavioral_ddr")
            else soc.gen_cached_tier.gen_behavioral_ddr.ddr_model
        )
        model.sim_load_image.value = 1


def initialize_wrapper_resets(dut: Any) -> None:
    """Supply asserted reset from the FPGA wrapper at startup."""
    # The FPGA wrapper supplies an asserted reset at the platform boundary.
    # Its reset pipeline is outside the ASIC design's randomized state.
    if hasattr(dut, "cpu_and_memory_subsystem"):
        for name in (
            "reset_synchronizer_shift_register",
            "reset_synchronized",
            "reset_div4_synchronizer_shift_register",
        ):
            signal = getattr(dut, name)
            signal.value = Immediate((1 << len(signal)) - 1)
        if os.environ.get("FROST_CPU_PERIOD_PS") or hasattr(
            dut, "gen_external_reset_pair"
        ):
            pair = dut.gen_external_reset_pair.external_reset
            for stage_name in ("reset_a", "reset_b", "peer_a", "peer_b"):
                chain = getattr(pair, stage_name).chain_q
                chain.value = Immediate((1 << len(chain)) - 1)


async def prepare_program_start(dut: Any) -> None:
    """Settle startup events before driving clocks and cold reset."""
    for name in (
        "i_clk",
        "i_cpu_clk",
        "i_clk_div4",
        "i_jtag_tck",
        "i_nic_tx_clk",
        "i_nic_rx_clk",
        "i_nic_1g_tx_clk",
        "i_nic_1g_rx_clk",
    ):
        if hasattr(dut, name):
            getattr(dut, name).value = Immediate(0)
    dut.i_rst_n.value = Immediate(0)
    dut.i_instr_mem_en.value = Immediate(0)
    if hasattr(dut, "i_power_on_rst"):
        dut.i_power_on_rst.value = Immediate(0)
    initialize_wrapper_resets(dut)
    await Timer(1, unit="ps")
    history = _nic_reset_history(dut)
    for seen in history:
        seen.value = Immediate(0)
    if history:
        platform = dut.cpu_and_memory_subsystem
        request = (
            platform.soc.reset_request_soc
            if hasattr(platform, "soc")
            else platform.rst_core_next
        )
        assert int(request.value), "NIC startup requires system reset"


async def generate_divided_clock(
    dut: Any,
    *,
    core_clock: Any | None = None,
    image_loader: Callable[[Any], None] = load_program_images,
    arm_assertions: bool = True,
) -> None:
    """Generate i_clk_div4 with four times i_clk's period and aligned rising edges.

    The dc_fifo crosses binary pointers without Gray coding and requires
    related clocks. Toggle i_clk_div4 on every second i_clk rising edge.
    Hold power-on reset for eight SoC edges and at least four CPU edges.
    """
    clock_edge = RisingEdge(dut.i_clk)
    divided = dut.i_clk_div4
    level = 0
    initialize_wrapper_resets(dut)
    # Establish idle inputs before HDL evaluates a possible startup clock edge.
    dut.i_power_on_rst.value = Immediate(0)
    divided.value = Immediate(level)
    cpu_reset = cocotb.start_soon(
        _assert_power_on_reset(
            dut, cpu_clock(dut) if core_clock is None else core_clock
        )
    )
    for _ in range(4):
        await clock_edge
        await clock_edge
        level ^= 1
        divided.value = level
    if cpu_reset.done():
        await _release_power_on_reset(dut, cpu_reset)
    else:
        cocotb.start_soon(_release_power_on_reset(dut, cpu_reset))
    for _ in range(5):
        await clock_edge
        await clock_edge
        level ^= 1
        divided.value = level
    await ReadWrite()
    image_loader(dut)
    # Start once per test, even when a program reloads its images later.
    # The startup smoke uses its own loader for a jump to itself at zero.
    if image_loader is load_program_images:
        cocotb.start_soon(check_program_entry(dut, core_clock))
    cocotb.start_soon(_arm_simulation_assertions(cpu_reset, arm_assertions))
    while True:
        await clock_edge
        await clock_edge
        level ^= 1
        divided.value = level


# The NIC's MAC clock period (frost.sv i_nic_tx_clk and i_nic_rx_clk): 1.75
# core periods (5.25 ns against the 3 ns core clock), unrelated to the core
# clock. The X3 build clocks the MAC from its transceiver at 161.13 MHz.
NIC_MAC_CLK_PERIOD_PS = 2 * int(CLK_PERIOD_NS * 875)


def start_nic_mac_clocks(dut: Any, edges_without_delay: bool = False) -> None:
    """Drive aligned NIC MAC clocks and PHY status.

    RAW_LOOPBACK=1 in frost.sv feeds raw TX words to RX without crossing logic,
    so both clocks must toggle in the same evaluation. Check alignment in both
    directions with check_nic_mac_clocks_aligned.

    Top-level simulation ports do not inherit defaults for omitted instance
    ports. Drive shared-clock and transceiver-ready status here. nic_loopback
    uses raw loopback; nic_echo's peer drives the wire.

    edges_without_delay starts the clocks with start_clocks. The core clock
    must then come from start_clocks too, so that edges of both that share a
    time step still reach one evaluation.
    """
    mac_clocks = (dut.i_nic_tx_clk, dut.i_nic_rx_clk)
    if edges_without_delay:
        start_clocks(mac_clocks, NIC_MAC_CLK_PERIOD_PS)
    else:
        for mac_clock in mac_clocks:
            Clock(mac_clock, NIC_MAC_CLK_PERIOD_PS, unit="ps").start()
    dut.i_nic_tx_clk_ok.value = 1
    dut.i_nic_rx_clk_ok.value = 1
    dut.i_nic_phy_status.value = 0b01111
    dut.i_nic_rx_raw_data.value = 0
    dut.i_nic_rx_raw_valid.value = 0
    dut.i_nic_rx_signal_ok.value = 0
    cocotb.start_soon(check_nic_mac_clocks_aligned(dut.i_nic_tx_clk, dut.i_nic_rx_clk))
    cocotb.start_soon(check_nic_mac_clocks_aligned(dut.i_nic_rx_clk, dut.i_nic_tx_clk))


def hold_nic_without_mac_clocks(dut: Any, access_signals: tuple[Any, ...]) -> None:
    """Drive the NIC's ports as on a board with no link clock.

    Both MAC clocks stay low and their clock-OK levels are low, so the NIC's
    reset controller keeps the MAC domains in reset and neither direction
    READY (hw/rtl/peripherals/nic/README.md). FROST_NIC_MAC_CLOCKS=0 selects
    this mode. Each access signal triggers fail_on_nic_access. The SoC's
    nic_access_q records register transactions after local reset. TestRIG
    ties off the NIC register port and supplies no access signals.
    """
    dut.i_nic_tx_clk.value = 0
    dut.i_nic_rx_clk.value = 0
    dut.i_nic_tx_clk_ok.value = 0
    dut.i_nic_rx_clk_ok.value = 0
    dut.i_nic_phy_status.value = 0b01111
    dut.i_nic_rx_raw_data.value = 0
    dut.i_nic_rx_raw_valid.value = 0
    dut.i_nic_rx_signal_ok.value = 0
    for signal in access_signals:
        cocotb.start_soon(fail_on_nic_access(signal))


async def fail_on_nic_access(signal: Any) -> None:
    """Fail the test when a guarded NIC access signal rises."""
    await RisingEdge(signal)
    raise AssertionError(
        "the program accessed the NIC's registers but runs without the NIC's MAC "
        "clocks; run with FROST_NIC_MAC_CLOCKS=1"
    )


async def check_nic_mac_clocks_aligned(
    watched: Any, other: Any, cycles: int = 16
) -> None:
    """Require both clocks to change in the same evaluation.

    An edge callback sees the other clock's old level if it changes in a later
    evaluation of the same step. Running the check in both directions catches
    either ordering. The clocks have fixed periods, so check the first cycles.
    """
    for _ in range(cycles):
        for edge, level in ((RisingEdge, 1), (FallingEdge, 0)):
            await edge(watched)
            other_level = int(other.value)
            assert other_level == level, (
                f"one NIC MAC clock is {other_level} at the other's edge to "
                f"{level}: the raw loopback needs one clock edge for both "
                "directions"
            )


# Reset and rerun to check that the program reinitializes its state.
# Set to 1 for ISA tests that modify .text-resident data (e.g. riscv-tests rvc).
NUM_RUNS = int(os.environ.get("COCOTB_NUM_RUNS", 2))

# i_clk cycles to hold i_rst_n low, before the first run and between runs.
# frost.sv needs at least 20 (five i_clk_div4 cycles) so that each dual-clock
# FIFO applies reset on its i_clk_div4 side while its i_clk side is still held.
RESET_CYCLES = 20


async def check_program_entry(dut: Any, clock: Any | None = None) -> None:
    """Check the reset instruction once per boot, including the post-verdict drain."""
    # A standalone SoC has no CPU. TestRIG injects its own instruction
    # stream. The RVFI memory configuration runs the ordinary boot image.
    platform = getattr(dut, "cpu_and_memory_subsystem", None)
    if platform is None or (
        hasattr(platform, "u_rvfi_dii") and not hasattr(platform, "soc")
    ):
        return
    cpu = platform.cpu.hart.cpu_inst if hasattr(platform, "soc") else platform.cpu_inst
    reset = cpu.rst_self
    retired = cpu.instruction_retired_count
    priv = cpu.csr_priv
    valid, pc = cpu.dbg_rob_commit_reg_valid, cpu.dbg_rob_commit_reg_pc
    valid2, pc2 = cpu.dbg_rob_commit_2_reg_valid, cpu.dbg_rob_commit_2_reg_pc
    edge = RisingEdge(cpu_clock(dut) if clock is None else clock)
    seen = False
    while True:
        await edge
        if reset.value:
            seen = False
        elif retired.value and int(priv.value) == 3:
            # Both valid registered commit slots share csr_priv. A trap or
            # privilege return that changes csr_priv sets flush_all on the
            # same edge and masks both valid bits. Count a zero PC only in a
            # valid slot.
            if valid.value and int(pc.value) == 0:
                assert not seen, "program restarted without reset (PC 0, slot 1)"
                seen = True
            if valid2.value and int(pc2.value) == 0:
                assert not seen, "program restarted without reset (PC 0, slot 2)"
                seen = True


class UartMonitor:
    """Monitor UART output from the CPU and collect characters."""

    def __init__(self, dut: Any) -> None:
        """Initialize the UART monitor with the DUT handle."""
        self.dut = dut
        self.output_buffer = ""
        self._running = True

    async def start(self) -> None:
        """Start monitoring UART output in the background."""
        cocotb.start_soon(self._monitor_uart())

    def stop(self) -> None:
        """Stop the monitor."""
        self._running = False

    def clear(self) -> None:
        """Clear the output buffer for a new run."""
        self.output_buffer = ""

    async def _monitor_uart(self) -> None:
        """Monitor UART write signals and collect characters."""
        clock_edge = RisingEdge(self.dut.i_clk)
        try:
            platform = self.dut.cpu_and_memory_subsystem
            wr_en, wr_data = platform.o_uart_wr_en, platform.o_uart_wr_data
        except AttributeError:
            if os.environ.get("FROST_SELECTIVE_VISIBILITY") == "1":
                raise
            # The UART signals may be optimized out in some simulators.
            wr_en = wr_data = None
        while self._running:
            await clock_edge
            if wr_en is None:
                continue
            uart_wr_en = wr_en.value
            if uart_wr_en.is_resolvable and uart_wr_en == 1:
                uart_data = _resolved_int(wr_data.value)
                if uart_data is not None:
                    char = chr(uart_data)
                    self.output_buffer += char
                    if not os.environ.get("FROST_EXPECTED_CONSOLE"):
                        print(char, end="", flush=True)

    def cpu_bytes(self) -> bytes:
        """Invert chr(byte) one for one, independent of stdout encoding and logs."""
        return self.output_buffer.encode("latin-1")

    def contains(self, text: str) -> bool:
        """Check if the output buffer contains the given text."""
        return text in self.output_buffer

    def get_output(self) -> str:
        """Get the complete output buffer."""
        return self.output_buffer


def _uart_bit_cycles(dut: Any) -> int:
    """Return i_clk_div4 cycles per UART bit, as uart_tx and uart_rx compute it.

    Both run on clk_div4 with CLK_FREQ_HZ/4 as their clock, so a bit lasts
    (CLK_FREQ_HZ/4) / BAUD_RATE cycles.
    """
    clk_freq_handle = (
        dut.CLK_FREQ_HZ
        if os.environ.get("FROST_SELECTIVE_VISIBILITY") == "1"
        else getattr(dut, "CLK_FREQ_HZ", None)
    )
    clk_freq = _read_u64(clk_freq_handle)
    if clk_freq is None:
        clk_freq = UART_CLK_FREQ_HZ_DEFAULT
    return max(1, (clk_freq // 4) // UART_BAUD_RATE)


class UartLineMonitor:
    """Decode o_uart_tx as 8N1 bytes, sampling bit centers on i_clk_div4.

    This observes bytes after the TX FIFO crossing and transmitter;
    UartMonitor observes CPU writes before the FIFO. Require a high-to-low
    start transition so reset's low level cannot start a frame. A low stop
    bit is a framing error.
    """

    def __init__(self, dut: Any) -> None:
        """Bind the TX pin and take the bit time from CLK_FREQ_HZ."""
        self.dut = dut
        self.bit_cycles = _uart_bit_cycles(dut)
        self.decoded = bytearray()
        self.framing_errors = 0
        self._running = True
        self._generation = 0

    async def start(self) -> None:
        """Start decoding in the background."""
        cocotb.start_soon(self._decode())

    def stop(self) -> None:
        """Stop decoding."""
        self._running = False

    def clear(self) -> None:
        """Forget what was decoded, and drop a frame in flight (a reset follows)."""
        self.decoded = bytearray()
        self.framing_errors = 0
        self._generation += 1

    async def _wait(self, cycles: int) -> None:
        """Wait a number of i_clk_div4 cycles."""
        for _ in range(cycles):
            await RisingEdge(self.dut.i_clk_div4)

    def _level(self) -> int:
        """Sample the TX pin; an unresolvable value reads as low."""
        value = self.dut.o_uart_tx.value
        return int(value) if value.is_resolvable else 0

    async def _decode(self) -> None:
        """Wait for each start bit, then sample the data and stop bits."""
        idle = False
        while self._running:
            await RisingEdge(self.dut.i_clk_div4)
            if not idle:
                idle = self._level() == 1
                continue
            if self._level() != 0:
                continue
            generation = self._generation
            await self._wait(self.bit_cycles // 2)
            value = 0
            for bit in range(UART_DATA_BITS):
                await self._wait(self.bit_cycles)
                value |= self._level() << bit
            await self._wait(self.bit_cycles)
            stop = self._level()
            idle = False
            if generation != self._generation:
                continue
            if stop != 1:
                self.framing_errors += 1
            self.decoded.append(value)


async def check_uart_line(
    dut: Any,
    uart_monitor: UartMonitor,
    line_monitor: UartLineMonitor,
    transcript: bytes | None = None,
) -> None:
    """Compare complete 8N1 frames through FIFO and transmitter idle.

    Include writes such as the newline following PASS. Allow twelve bit times
    per outstanding byte and watch the idle tail for surplus bytes.
    """
    pending = max(len(uart_monitor.get_output()), len(transcript or b""))
    owed = max(0, pending - len(line_monitor.decoded))
    frame = 12 * line_monitor.bit_cycles * 4
    idle_target = 20 * line_monitor.bit_cycles * 4 if transcript is not None else frame
    idle = 0
    for _ in range((owed + 4) * frame + 1000):
        await RisingEdge(dut.i_clk)
        if int(dut.uart_tx_empty.value) and int(dut.o_uart_tx.value):
            idle += 1
            if idle >= idle_target:
                break
        else:
            idle = 0
    else:
        raise AssertionError("UART TX did not become idle")
    expected = uart_monitor.cpu_bytes() if transcript is None else transcript
    source = "the CPU's writes" if transcript is None else "the expected transcript"
    decoded = bytes(line_monitor.decoded)
    if uart_monitor.contains(FAIL_MARKER):
        raise AssertionError("Program printed <<FAIL>> while draining UART TX")
    if line_monitor.framing_errors:
        raise AssertionError(
            f"UART TX line: {line_monitor.framing_errors} framing error(s)"
        )
    if decoded != expected:
        mismatch = next(
            (
                i
                for i, (a, b) in enumerate(zip(decoded, expected, strict=False))
                if a != b
            ),
            min(len(decoded), len(expected)),
        )
        raise AssertionError(
            f"UART TX line carried {len(decoded)} of {len(expected)} bytes and "
            f"differs from {source} at byte {mismatch}: "
            f"line {decoded[mismatch : mismatch + 16]!r}, "
            f"expected {expected[mismatch : mismatch + 16]!r}"
        )
    if transcript is None:
        cocotb.log.info(f"UART TX line matches the CPU's {len(expected)} bytes")
    else:
        assert uart_monitor.cpu_bytes() == transcript, (
            "CPU UART writes differ from the expected transcript"
        )
        cocotb.log.info(f"UART TX line matches {source} ({len(expected)} bytes)")


_MIDRESET_CPU = "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo"
_MIDRESET_HOME = "cpu_and_memory_subsystem.cpu.cluster_memory.gen_coherent_tier.home"


async def _mid_traffic_reset(dut: Any, uart_monitor: Any, line_monitor: Any) -> None:
    """Reset the running program in the middle of traffic (FROST_MIDRESET=1).

    The reset falls in a cycle with a valid MEM_RS or INT_RS stage2, a held home memory
    request and a home endpoint in Work or WaitC, so the run that follows starts from a
    mid-traffic reset.
    """
    stage2 = [
        s
        for s in (
            _get_signal(dut, f"{_MIDRESET_CPU}.u_mem_rs.stage2_valid"),
            _get_signal(dut, f"{_MIDRESET_CPU}.u_int_rs.stage2_valid"),
        )
        if s is not None
    ]
    memory_out = _get_signal(dut, f"{_MIDRESET_HOME}.memory_out_valid")
    completions = _get_signal(dut, f"{_MIDRESET_HOME}.completions")
    assert memory_out is not None and completions is not None, (
        "mid-traffic reset: home probe signals not found"
    )
    phases = []
    for slot in range(64):
        try:
            phases.append(completions.gen_endpoint[slot].endpoint.phase_q)
        except (AttributeError, IndexError, TypeError):
            break
    assert len(stage2) == 2 and phases, "mid-traffic reset: probe signals not found"
    limit = int(os.environ.get("FROST_MIDRESET_LIMIT", "200000"))
    for cycle in range(limit):
        await RisingEdge(dut.i_clk)
        rs = [int(s.value) for s in stage2]
        live = [i for i, ph in enumerate(phases) if int(ph.value) in (1, 2)]
        if any(rs) and int(memory_out.value) and live:
            cocotb.log.info(
                f"=== Mid-traffic reset at cycle {cycle}: stage2_valid mem/int={rs}, "
                f"memory_out_valid=1, endpoints in Work/WaitC={live} ==="
            )
            break
    else:
        raise AssertionError(
            f"mid-traffic reset: no qualifying cycle in {limit} cycles"
        )
    dut.i_rst_n.value = 0
    for _ in range(RESET_CYCLES):
        await RisingEdge(dut.i_clk)
    uart_monitor.clear()
    if line_monitor is not None:
        line_monitor.clear()
    dut.i_rst_n.value = 1


# Optional per-platform prefixes whose generate scopes vary across build
# configurations (behavioral DDR location in cached vs uncached builds).
_SELECTIVE_OPTIONAL_SIGNAL_PREFIXES: tuple[str, ...] = (
    "cpu_and_memory_subsystem.soc.gen_behavioral_ddr.",
    "cpu_and_memory_subsystem.soc.gen_cached_tier.",
)


def _lookup_signal(dut: Any, path: str) -> Any | None:
    """Resolve a dotted signal path without raising on missing scopes."""
    obj = dut
    for part in path.split("."):
        if not hasattr(obj, part):
            return None
        obj = getattr(obj, part)
    return obj


def _get_signal(dut: Any, path: str) -> Any | None:
    """Get a nested signal by dotted path, raising if unlisted on selective frost."""
    sig = _lookup_signal(dut, path)
    if (
        sig is None
        and os.environ.get("FROST_SELECTIVE_VISIBILITY") == "1"
        and not path.startswith(_SELECTIVE_OPTIONAL_SIGNAL_PREFIXES)
    ):
        raise AttributeError(
            f"Could not resolve signal {path} "
            "(selective-visibility frost build; list the signal in "
            "hw/sim/frost_cocotb_visibility.vlt or run with "
            "FROST_FULL_VISIBILITY=1)"
        )
    return sig


def _first_signal(dut: Any, paths: list[str]) -> Any | None:
    """Return the first resolvable signal from a list of dotted paths."""
    for path in paths:
        sig = _lookup_signal(dut, path)
        if sig is not None:
            return sig
    if os.environ.get("FROST_SELECTIVE_VISIBILITY") == "1" and not all(
        path.startswith(_SELECTIVE_OPTIONAL_SIGNAL_PREFIXES) for path in paths
    ):
        joined = ", ".join(paths)
        raise AttributeError(
            f"Could not resolve any candidate signal ({joined}) "
            "(selective-visibility frost build; list a candidate in "
            "hw/sim/frost_cocotb_visibility.vlt or run with "
            "FROST_FULL_VISIBILITY=1)"
        )
    return None


@functools.cache
def _load_imem_predecode_model() -> Any:
    """Load the instruction image packer and RVC expansion model."""
    path = (
        Path(__file__).resolve().parents[2]
        / "sw"
        / "common"
        / "generate_imem_predecode_init.py"
    )
    spec = importlib.util.spec_from_file_location("generate_imem_predecode_init", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_rvc_expand() -> Callable[[int], tuple[int, bool]]:
    """Read the RVC expansion function from the instruction image model."""
    rvc_expand: Callable[[int], tuple[int, bool]] = (
        _load_imem_predecode_model().rvc_expand
    )
    return rvc_expand


# A LogicArray is resolvable when every bit is 0, 1, L or H. Its
# is_resolvable property builds a Logic object for every bit, too slow for
# wide signals read every cycle, so _resolved_int checks the bit string, which
# cocotb keeps in upper case.
_UNRESOLVABLE_BIT = re.compile("[^01LH]")


def _resolved_int(value: Any) -> int | None:
    """Return a signal value as int, or None if a bit is not resolvable."""
    if isinstance(value, LogicArray):
        if _UNRESOLVABLE_BIT.search(str(value)):
            return None
        return int(value)
    if value.is_resolvable:
        return int(value)
    return None


def _read_int(signal: Any) -> int | None:
    """Read a signal as int, return None if not resolvable."""
    if signal is None:
        return None
    if isinstance(signal, int):
        return signal
    if isinstance(signal, _StructField):
        return signal.read()
    try:
        value = signal.value
    except AttributeError:
        return None
    return _resolved_int(value)


def _read_bool(signal: Any) -> bool | None:
    """Read a signal as bool, return None if not resolvable."""
    value = _read_int(signal)
    if value is None:
        return None
    return bool(value)


def _require_signals(check: str, handles: dict[str, Any]) -> None:
    """Fail if any handle is None; check names the enabling environment variable."""
    missing = sorted(path for path, handle in handles.items() if handle is None)
    if missing:
        raise AssertionError(
            f"{check} needs signals this build does not expose: {', '.join(missing)}"
        )


class _PackedStruct:
    """Named fields of a packed struct, read through its whole-vector handle.

    Verilator's VPI exposes a packed struct as one vector, with no handles for
    its members. The layout is a cocotb_tests.cpu_structs list of (name,
    width) pairs, MSB first, and its widths must add up to the vector's width.
    """

    def __init__(self, handle: Any, layout: list[tuple[str, int]], path: str) -> None:
        """Map each field to its bit slice, checking the layout's total width."""
        total = sum(width for _, width in layout)
        if len(handle) != total:
            raise AssertionError(
                f"{path} is {len(handle)} bits wide, but its cpu_structs layout "
                f"adds up to {total}"
            )
        self.handle = handle
        self.slices: dict[str, tuple[int, int]] = {}
        for name, width in layout:
            total -= width
            self.slices[name] = (total, (1 << width) - 1)

    def read(self) -> int | None:
        """Return the whole struct as an int, or None if unresolvable."""
        return _read_int(self.handle)

    def field(self, packed: int, name: str) -> int:
        """Extract one field from a value that read() returned."""
        lsb, mask = self.slices[name]
        return (packed >> lsb) & mask


def _packed_struct(
    dut: Any, path: str, layout: list[tuple[str, int]], check: str
) -> _PackedStruct:
    """Look up a packed-struct signal that an opt-in check needs.

    Raises:
        AssertionError: If the signal is missing or its width does not
            match the layout.
    """
    handle = _get_signal(dut, path)
    _require_signals(check, {path: handle})
    return _PackedStruct(handle, layout, path)


class _StructField:
    """Expose a _PackedStruct member to _read_int and _read_bool."""

    def __init__(self, struct: _PackedStruct, name: str) -> None:
        """Bind the struct and the member's name."""
        self.struct = struct
        self.name = name

    def read(self) -> int | None:
        """Return the member, or None if the struct is unresolvable."""
        packed = self.struct.read()
        return None if packed is None else self.struct.field(packed, self.name)


def _struct_field(
    dut: Any, path: str, layout: list[tuple[str, int]], name: str
) -> _StructField | None:
    """Look up one member of a packed-struct signal for a diagnostic.

    Returns None when the struct is missing, as _get_signal does. A struct
    whose width differs from its layout raises, since every member would read
    wrong.
    """
    handle = _get_signal(dut, path)
    if handle is None:
        return None
    return _StructField(_PackedStruct(handle, layout, path), name)


async def ddr_write_watch(dut: Any) -> None:
    """Log behavioral-DDR writes in a watched window.

    FROST_DDR_WATCH_LO and FROST_DDR_WATCH_HI are hex addresses relative to
    0x80000000. Pair accepted AW addresses with W beats and log their time,
    relative and absolute addresses, strobes, and full line data. Timestamps
    can be compared with a retire trace recorded with FROST_RETIRE_TRACE=1.
    """
    lo = int(os.environ.get("FROST_DDR_WATCH_LO", "0"), 16)
    hi = int(os.environ.get("FROST_DDR_WATCH_HI", "0"), 16)
    if hi <= lo:
        return
    base = "cpu_and_memory_subsystem.soc.gen_behavioral_ddr.ddr_model"
    from cocotb_tests.cache.cmo_ddr_watch import WritePairs

    ddr = _get_signal(dut, base)
    if ddr is None:
        cocotb.log.warning("ddr_write_watch: model signals not resolvable; disabled")
        return
    cocotb.log.info(f"ddr_write_watch: armed for [{lo:#x}, {hi:#x}) (region-relative)")
    pairs = WritePairs()
    hits = 0
    while True:
        await RisingEdge(dut.i_clk)
        pair = pairs.sample(ddr)
        if pair is not None:
            _, addr, data, strb, _ = pair
            if lo <= addr < hi:
                hits += 1
                cocotb.log.info(
                    f"DDRWATCH t={get_sim_time('ns')} "
                    f"addr={addr:#010x} abs={addr + 0x80000000:#010x} "
                    f"strb={strb:#010x} data={data:#066x}"
                )
                if hits > 4000:
                    cocotb.log.warning("ddr_write_watch: hit cap reached; muting")
                    return


async def bp_trace(dut: Any) -> None:
    """Log the front end each cycle from the first packet IF serves in a PC window.

    FROST_BP_TRACE_LO/FROST_BP_TRACE_HI (hex) bound the window; after
    FROST_BP_TRACE_SKIP (default 0) packets in the window the watcher logs
    FROST_BP_TRACE_CYCLES (default 300) consecutive cycles.
    """
    lo_env = os.environ.get("FROST_BP_TRACE_LO", "")
    hi_env = os.environ.get("FROST_BP_TRACE_HI", "")
    if not lo_env or not hi_env:
        return
    lo, hi = int(lo_env, 16), int(hi_env, 16)
    limit = int(os.environ.get("FROST_BP_TRACE_CYCLES", "300"))
    skip = int(os.environ.get("FROST_BP_TRACE_SKIP", "0"))
    cpu = "cpu_and_memory_subsystem.cpu.hart.cpu_inst"
    ifs = f"{cpu}.if_stage_inst"
    pds = f"{cpu}.pd_stage_inst"
    flags = {
        "f0l": f"{ifs}.f0_launch",
        "f1a": f"{ifs}.f1_accept",
        "f1ca": f"{ifs}.f1_collapsed_accept",
        "stop": f"{ifs}.q_stop_fetch",
        "f1rst": f"{ifs}.f1_resteer",
        "fbtb": f"{ifs}.f1_false_btb",
        "s1v": f"{ifs}.s1_valid",
        "s2v": f"{ifs}.s2_valid",
        "btb": f"{ifs}.f0_btb_valid",
        "steer": f"{ifs}.f0_btb_steer_now",
        "pdcand": f"{pds}.pd_backing_candidate_r",
        "pdcand2": f"{pds}.pd_backing_candidate_2_r",
        "pdbr": f"{pds}.pd_backing_redirect_r",
        "pdbr2": f"{pds}.pd_backing_redirect_2_r",
        "pdr": f"{pds}.pd_redirect_r",
        "j1": f"{pds}.pd_slot1_jump",
        "j2": f"{pds}.pd_slot2_jump",
    }
    vals = {
        "pc": f"{ifs}.s1_pc",
        "opc": f"{ifs}.o_pc",
        "tw": f"{ifs}.pc_tage_lookup",
        "bh": f"{pds}.i_backing_hit",
        "bc": f"{pds}.i_backing_compressed",
    }
    fsig = {}
    vsig = {}
    for k, path in flags.items():
        sig = _get_signal(dut, path)
        if sig is None:
            cocotb.log.warning(f"bp_trace: {path} not resolvable")
        else:
            fsig[k] = sig
    for k, path in vals.items():
        sig = _get_signal(dut, path)
        if sig is None:
            cocotb.log.warning(f"bp_trace: {path} not resolvable")
        else:
            vsig[k] = sig
    pc_sig = vsig.get("pc")
    if pc_sig is None:
        return
    cocotb.log.info(f"bp_trace: armed for [{lo:#x}, {hi:#x}]")
    cycle = 0
    seen = 0
    logged = 0
    while logged < limit:
        await RisingEdge(cpu_clock(dut))
        cycle += 1
        pc = _read_int(pc_sig)
        if logged == 0:
            if pc is None or not (lo <= pc <= hi):
                continue
            seen += 1
            if seen <= skip:
                continue
        logged += 1
        on = " ".join(k for k, sig in fsig.items() if _read_bool(sig))
        vv = " ".join(
            f"{k}={(_read_int(sig) if _read_int(sig) is None else hex(_read_int(sig) or 0))}"
            for k, sig in vsig.items()
        )
        cocotb.log.info(f"BPTRACE c={cycle} {vv} | {on}")


async def bp_count(dut: Any) -> None:
    """Log cumulative retired instructions, branches, mispredictions and PD redirects.

    FROST_BP_COUNT (cycles) sets the logging interval; unset disables the watcher.
    """
    every_env = os.environ.get("FROST_BP_COUNT", "")
    if not every_env:
        return
    every = int(every_env)
    cpu = "cpu_and_memory_subsystem.cpu.hart.cpu_inst"
    names = {
        "instret": f"{cpu}.instruction_retired_count",
        "branches": f"{cpu}.commit_branch_retired_count",
        "mispredicts": f"{cpu}.commit_branch_mispredict_count",
        "pdredir": f"{cpu}.pd_stage_inst.pd_redirect_r",
    }
    sigs = {}
    for k, path in names.items():
        sig = _get_signal(dut, path)
        if sig is None:
            cocotb.log.warning(f"bp_count: {path} not resolvable; disabled")
            return
        sigs[k] = sig
    totals = dict.fromkeys(names, 0)
    cycle = 0
    while True:
        await RisingEdge(cpu_clock(dut))
        cycle += 1
        for k, sig in sigs.items():
            totals[k] += _read_int(sig) or 0
        if cycle % every == 0:
            ins = totals["instret"]
            mpki = 1000.0 * totals["mispredicts"] / ins if ins else 0.0
            cocotb.log.info(
                f"BPCOUNT c={cycle} instret={ins} branches={totals['branches']} "
                f"mispredicts={totals['mispredicts']} pdredir={totals['pdredir']} mpki={mpki:.2f}"
            )


async def l0_hit_watch(dut: Any) -> None:
    """Log every L0 fast-path hit served inside a watched absolute window.

    Enabled by FROST_L0_WATCH_LO/FROST_L0_WATCH_HI (hex, absolute addresses).
    Pairs with ddr_write_watch: joining the two logs offline tracks the
    window's DDR contents over time and can expose a hit that returned stale
    data.
    """
    lo = int(os.environ.get("FROST_L0_WATCH_LO", "0"), 16)
    hi = int(os.environ.get("FROST_L0_WATCH_HI", "0"), 16)
    if hi <= lo:
        return
    lq = "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_lq"
    hit = _get_signal(dut, f"{lq}.cache_hit_fast_path")
    addr = _get_signal(dut, f"{lq}.u_l0_cache.i_lookup_addr")
    data = _get_signal(dut, f"{lq}.u_l0_cache.o_lookup_data")
    if None in (hit, addr, data):
        cocotb.log.warning("l0_hit_watch: signals not resolvable; disabled")
        return
    cocotb.log.info(f"l0_hit_watch: armed for [{lo:#x}, {hi:#x}) (absolute)")
    hits = 0
    while True:
        await RisingEdge(cpu_clock(dut))
        if _read_bool(hit):
            a = _read_int(addr) or 0
            if lo <= a < hi:
                hits += 1
                d = _read_int(data) or 0
                cocotb.log.info(
                    f"L0HIT t={get_sim_time('ns')} addr={a:#010x} data={d:#018x}"
                )
                if hits > 6000:
                    cocotb.log.warning("l0_hit_watch: hit cap reached; muting")
                    return


class FefuzzActivity:
    """Count accepted front-end events originating in the generated program."""

    def __init__(self, dut: Any) -> None:
        """Bind the two fetch slots and the linked range of fe_run and its callees."""
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.pd = self.cpu.pd_stage_inst
        self.pc = self.cpu.if_stage_inst.pc_controller_inst
        base = "cpu_and_memory_subsystem.cpu.hart.cpu_inst.pd_stage_inst."
        self.fetch_packets = [
            _packed_struct(dut, base + name, IF_TO_PD_FIELDS, "fefuzz ITT hit")
            for name in ("i_from_if_to_pd", "i_from_if_to_pd_2")
        ]
        elf = program_elf_path("fefuzz")
        nm = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "nm"
        symbols = subprocess.check_output([nm, "-S", str(elf)], text=True, timeout=15)
        span = re.search(r"^([\da-f]+)\s+([\da-f]+)\s+T fe_run$", symbols, re.M)
        assert span and int(span[2], 16), f"Missing generated fe_run range in {elf}"
        self.start = int(span[1], 16)
        self.end = self.start + int(span[2], 16)
        self.counts = dict.fromkeys(
            (
                "itt_hit",
                "direction_slot1",
                "direction_slot2",
                "backing",
                "indirect",
                "early",
            ),
            0,
        )
        # Only a build with ColdReturnRedirect set redirects these in PD.
        if int(self.pd.COLD_RETURN.value):
            self.counts["cold_return"] = 0

    def sample(self) -> None:
        """Sample the transaction consumed at this CPU edge, once per acceptance."""
        if int(self.cpu.rst_self.value):
            return
        if int(self.cpu.tage_pd_accept.value):
            hits = int(self.pd.i_itt_hit.value) & int(self.pd.o_itt_eligible.value)
            for slot, packet in enumerate(self.fetch_packets):
                if hits & (1 << slot):
                    value = packet.read()
                    assert value is not None, "Unresolved PC on an accepted ITT hit"
                    if self.start <= packet.field(value, "program_counter") < self.end:
                        self.counts["itt_hit"] += 1
        if (
            int(self.pd.o_pd_redirect.value)
            and int(self.pc.o_pc_update_en.value)
            and int(self.pc.o_npc_sel.value) & (1 << 4)
            and self.start <= int(self.pd.pd_chk_pc.value) < self.end
        ):
            if int(self.pd.pd_itt_target_select_r.value):
                self.counts["indirect"] += 1
            elif int(self.pd.o_pd_backing_refresh.value):
                self.counts["backing"] += 1
            elif int(self.pd.pd_bc_redirect_r.value) or int(
                self.pd.pd_bc_redirect_2_r.value
            ):
                self.counts["cold_return"] += 1
            elif int(self.pd.pd_dir_redirect_1_r.value):
                self.counts["direction_slot1"] += 1
            elif int(self.pd.pd_dir_redirect_2_r.value):
                self.counts["direction_slot2"] += 1
        if (
            int(self.cpu.early_mispredict_active.value)
            and self.start <= int(self.cpu.early_mispredict_pc.value) < self.end
        ):
            self.counts["early"] += 1

    def verify(self, run_number: int, output: str) -> None:
        """Require the requested seed and at least one event in each class per boot."""
        seed = int(os.environ.get("FE_SEED", "1"), 0)
        counts = " ".join(f"{name}={count}" for name, count in self.counts.items())
        cocotb.log.info(f"Run {run_number} fefuzz seed {seed} activity: {counts}")
        assert re.search(rf"^fefuzz seed {seed} rounds ", output, re.M), (
            f"UART did not identify requested fefuzz seed {seed}"
        )
        missing = [name for name, count in self.counts.items() if count < 1]
        assert not missing, (
            f"fefuzz seed {seed} run {run_number} missing {', '.join(missing)}"
        )


async def _watch_deferred_sc(dut: Any, watch: "DeferredScCoverage") -> None:
    cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
    while True:
        await RisingEdge(cpu_clock(dut))
        await ReadOnly()
        if not int(dut.i_rst_n.value):
            continue
        if watch.deferred and int(cpu.trap_taken.value):
            assert int(cpu.trap_cause_internal.value) == MCAUSE_INTERRUPT_BIT | 7
            assert int(cpu.rob_trap_pc.value) == watch.sc_pc
            watch.takes += 1
            watch.deferred = False
        if (
            int(cpu.atomic_drain_wait_q.value)
            and not int(cpu.int_take_armed.value)
            and int(cpu.uncached_store_pending.value)
            and int(cpu.defer_atomic_start.value)
            and not int(cpu.device_start_hold.value)
            and not int(cpu.device_read_shield_q.value)
            and int(cpu.rob_trap_pc.value) == watch.sc_pc
            and int(cpu.u_tomasulo.lq_reservation_valid.value)
        ):
            watch.deferred = True


class DeferredScCoverage:
    """Check every uncached BRAM write and a timer take from a deferred SC."""

    def __init__(self, dut: Any) -> None:
        """Find the probe instruction and its counter in the running ELF."""
        self.dut = dut
        self.sc_pc = _load_symbol_address("irq_probe_sc", "irq_take_hold_test")
        self.counter = _load_symbol_address("irq_uncached_words", "irq_take_hold_test")
        assert self.sc_pc is not None and self.counter is not None
        self.writes: list[int] = []
        self.clear()

    def clear(self) -> None:
        """Reset the observations before each boot."""
        self.deferred = False
        self.takes = 0
        self.writes.clear()

    async def run(self) -> None:
        """Record writes on the SoC clock and deferred SCs on the CPU clock."""
        cocotb.start_soon(_watch_deferred_sc(self.dut, self))
        soc = self.dut.cpu_and_memory_subsystem.soc
        while True:
            await RisingEdge(self.dut.i_clk)
            await ReadOnly()
            if (
                int(self.dut.i_rst_n.value)
                and int(soc.data_memory_address_registered.value) == self.counter
                and (strobe := int(soc.data_memory_byte_write_enable_registered.value))
            ):
                assert strobe == 0xFF
                self.writes.append(int(soc.data_memory_write_data_registered.value))

    def verify(self, run_number: int) -> None:
        """Require the expected writes and a completed take at a deferred SC."""
        assert self.takes and not self.deferred, (
            f"run {run_number}: no completed timer take from a deferred uncached SC"
        )
        cocotb.log.info("Checked %d deferred SC timer takes", self.takes)
        start = 0x12345678FFFFFFF0
        assert len(self.writes) == 385, (
            f"BRAM writes including initialization: {len(self.writes)}"
        )
        for index, value in enumerate(self.writes):
            assert value == start + index, f"BRAM write {index}: {value:#x}"
        cocotb.log.info("Checked %d BRAM writes", len(self.writes))


class AmoInterruptCoverage:
    """Check AMO returns and timer overlap without adding work to the burst."""

    def __init__(self, dut: Any, uart: UartMonitor) -> None:
        """Find all copies of AMOADD.W in the compiler's unrolled burst."""
        self.dut = dut
        self.uart = uart
        code = _load_symbol_machine_code("main_on_ddr_stack", "amo_irq_torture")
        self.amo_pcs = {
            pc
            for pc, (insn, bits) in code.items()
            if bits == 32 and insn & 0xF800707F == 0x202F  # AMOADD.W
        }
        assert self.amo_pcs, "No AMOADD.W in main_on_ddr_stack"
        self.values: list[int] = []
        self.clear()

    def clear(self) -> None:
        """Start a new boot with no pending timing evidence."""
        self.values.clear()
        self.deferred = False
        self.overlaps = 0

    async def run(self) -> None:
        """Collect both retirement lanes and follow deferred interrupts."""
        cpu = self.dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        while True:
            await RisingEdge(cpu_clock(self.dut))
            await ReadOnly()
            if not int(self.dut.i_rst_n.value):
                continue
            if (
                int(cpu.dbg_commit_valid.value)
                and int(cpu.dbg_commit_pc.value) in self.amo_pcs
            ):
                self.values.append(int(cpu.dbg_commit_value.value))
            if (
                int(cpu.dbg_commit_2_valid.value)
                and int(cpu.dbg_commit_2_pc.value) in self.amo_pcs
            ):
                self.values.append(int(cpu.dbg_commit_2_value.value))

            # The AMO shield prevents a simultaneous take. Follow one
            # continuously armed request from the unfinished AMO to its trap.
            if not int(cpu.int_take_armed.value):
                self.deferred = False
            elif int(cpu.trap_taken.value):
                if (
                    self.deferred
                    and int(cpu.trap_cause_internal.value) == (1 << 63) | 7
                ):
                    self.overlaps += 1
                self.deferred = False
            elif (
                int(cpu.head_valid.value)
                and not int(cpu.head_done.value)
                and int(cpu.rob_trap_pc.value) in self.amo_pcs
            ):
                self.deferred = True

    def verify(self, run_number: int) -> None:
        """Check the round-robin sequence and require a deferred timer trap."""
        header = re.search(
            r"iters=(\d+) burst=(\d+) counters=(\d+)", self.uart.get_output()
        )
        assert header, "Missing AMO workload dimensions"
        iters, burst, counters = map(int, header.groups())
        assert len(self.values) == iters * burst, f"Retired {len(self.values)} AMOs"
        for index, old in enumerate(self.values):
            assert old == index // counters, (
                f"AMO {index} returned {old:#x}, expected {index // counters}"
            )
        assert self.overlaps, (
            f"run {run_number}: no timer trap deferred by an unfinished AMO"
        )
        cocotb.log.info(
            "Checked %d AMOs, %d overlapping timer traps",
            len(self.values),
            self.overlaps,
        )


class PointerMaskingInterruptCoverage:
    """Observe an IRQ pending in actual U mode while tagged stores are queued.

    The program checks the trap's saved privilege and the stores' backing data.
    These fixed signal paths establish the overlap, which software cannot see.
    """

    def __init__(self, dut: Any) -> None:
        """Bind the core signals without traversing the design hierarchy."""
        self.dut = dut
        cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.priv = cpu.csr_priv
        self.mode = cpu.csr_mmu_pm_mode
        self.pending = cpu.interrupt_pending
        self.stores = cpu.sq_count
        self.hits: dict[int, int] = {}

    def clear(self) -> None:
        """Start a new reset-to-pass coverage interval."""
        self.hits.clear()

    async def run(self) -> None:
        """Count simultaneous U privilege, PMM, IRQ and store occupancy."""
        while True:
            await RisingEdge(cpu_clock(self.dut))
            await ReadOnly()
            if not int(self.dut.i_rst_n.value):
                continue
            mode = int(self.mode.value)
            if (
                int(self.priv.value) == 0
                and mode in (2, 3)
                and int(self.pending.value)
                and int(self.stores.value) > 0
            ):
                self.hits[mode] = self.hits.get(mode, 0) + 1

    def verify(self, run_number: int) -> None:
        """Require the requested overlap independently for each PMLEN."""
        for mode in (2, 3):
            assert self.hits.get(mode, 0), (
                f"run {run_number}: no U-mode IRQ with stores queued at PMM={mode}"
            )
        cocotb.log.info(
            f"PMM U-mode IRQ with stores queued, run {run_number}: {self.hits} cycles"
        )


class RasRepairCoverage:
    """Check the RAS entry overwritten by g_short on f_slow's wrong path."""

    def __init__(self, dut: Any) -> None:
        """Locate both return PCs and the branch that triggers recovery."""
        self.dut = dut
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.stage = self.cpu.if_stage_inst
        self.slow = _load_symbol_address("repair_slow_link", "ras_repair_bench")
        self.short = _load_symbol_address("repair_short_link", "ras_repair_bench")
        self.branch = _load_symbol_address("slow_branch", "ras_repair_bench")
        assert None not in (self.slow, self.short, self.branch)
        self.clear()

    def clear(self) -> None:
        """Require a fresh overwrite and repair on each boot."""
        self.repairs = 0
        self.slot: int | None = None
        self.depth = 0
        self.overwritten = False

    async def run(self) -> None:
        """Follow one stack slot through the speculative pop, push and restore."""
        stage = self.stage
        clock = cpu_clock(self.dut)
        while True:
            await RisingEdge(clock)
            await ReadOnly()
            if int(self.cpu.i_rst.value):
                continue
            slot = int(stage.ras_tos.value)
            depth = int(stage.ras_valid_count.value)
            if depth:
                top = int(stage.ras_top.value)
                if top == self.slow:
                    self.slot = slot
                    self.depth = depth
                    self.overwritten = False
                elif top == self.short and slot == self.slot:
                    self.overwritten = True
            if (
                self.overwritten
                and int(self.cpu.early_mispredict_active.value)
                and int(self.cpu.early_mispredict_pc.value) == self.branch
            ):
                assert int(self.cpu.restored_ras_top.value) == self.slow
                assert int(self.cpu.restored_ras_tos.value) == self.slot
                assert int(self.cpu.restored_ras_valid_count.value) == self.depth
                # IF registers the restore before the stack applies it.
                await RisingEdge(clock)
                await ReadOnly()
                assert int(stage.ras_restore_q.value)
                await RisingEdge(clock)
                await ReadOnly()
                assert int(stage.ras_valid_count.value) == self.depth
                assert int(stage.ras_tos.value) == self.slot
                assert int(stage.ras_top.value) == self.slow
                self.repairs += 1
                self.overwritten = False

    def verify(self, run_number: int) -> None:
        """Reject a run in which the correct return was never at risk."""
        assert self.repairs, (
            f"Run {run_number}: no speculative RAS overwrite and repair"
        )
        self.dut._log.info("Run %d: witnessed %d RAS repairs", run_number, self.repairs)


class FastBtbContractCoverage:
    """Assert that every case of fast_btb_contract_test actually reaches its scenario.

    Tracks the microarchitectural reach milestones that software alone cannot
    distinguish from a trivially vacuous pass: speculative training before a
    flush, BTB survival across same-side trap/mret and mstatus writes, live hits
    on surviving entries and their EX recoveries, interior-halfword walk-past,
    Sv39 SFENCE.VMA and satp-write BTB clears, and FENCE.I clears of a backing-BTB
    entry whose JALR then becomes an addi or a JALR with another target.

    It also checks in every cycle outside reset that the backing BTB starts to
    clear in the cycle after a BTB invalidation and at no other time, and that
    after the FENCE.I the trained entry neither hits on the rewritten addi nor
    sends PD to the old target. ITTAGE has no clear and may send a rewritten
    JALR there.
    """

    _SYMBOLS = (
        "fbc_mh_nop",
        "fbc_mh_jalr",
        "fbc_mh_real",
        "fbc_mm_nop",
        "fbc_mm_jalr",
        "fbc_mm_real",
        "fbc_mm_stale",
        "fbc_ms_jalr",
        "fbc_ms_stale",
        "fbc_ms_real",
        "fbc_inner_p",
        "fbc_inner_mid",
        "fbc_page_alu",
        "fbc_ddr_buf",
    )
    _ADDI_A0_1 = 0x00150513
    _JALR_T0_8 = 0x00828067
    _JALR_T0_12 = 0x00C28067

    def __init__(self, dut: Any) -> None:
        """Resolve the predictor, fetch and predecode handles and the ELF symbols."""
        self.dut = dut
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.ifs = self.cpu.if_stage_inst
        self.btb = self.ifs.u_fetch_btb_2w
        self.backing = self.ifs.u_backing_btb
        self.pd = self.cpu.pd_stage_inst
        base = "cpu_and_memory_subsystem.cpu.hart.cpu_inst.pd_stage_inst."
        self.fetch_packets = [
            _packed_struct(dut, base + name, IF_TO_PD_FIELDS, "fast_btb_contract")
            for name in ("i_from_if_to_pd", "i_from_if_to_pd_2")
        ]
        commit_base = "cpu_and_memory_subsystem.cpu.hart.cpu_inst."
        self.commit_packets = [
            _packed_struct(dut, commit_base + name, COMMIT_FIELDS, "fast_btb_contract")
            for name in ("rob_commit_comb", "rob_commit_comb_2")
        ]
        elf = program_elf_path("fast_btb_contract_test")
        nm = os.environ.get("RISCV_PREFIX", "riscv64-linux-") + "nm"
        symbols = subprocess.check_output([nm, str(elf)], text=True, timeout=15)
        self.sym: dict[str, int] = {}
        for line in symbols.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[2] in self._SYMBOLS:
                self.sym[parts[2]] = int(parts[0], 16)
        missing = [s for s in self._SYMBOLS if s not in self.sym]
        assert not missing, f"fast_btb_contract_test missing ELF symbols: {missing}"
        self.counts: dict[str, int] = {}
        self._await_c4_clear = False
        self._c5_insn: int | None = None  # newest instruction at the site
        self._c5_trained = False  # the old jump has hit, with no clear since
        self._c5_clearing = False
        self.clear()

    def clear(self) -> None:
        """Reset every reach counter for a new run."""
        self._await_c4_clear = False
        self._c5_insn = None
        self._c5_trained = False
        self._c5_clearing = False
        self.retired_cases: dict[str, list[int]] = {"hit": [], "stale": []}
        self.counts = dict.fromkeys(
            (
                "c1_early_train_hit",
                "c1_early_train_miss",
                "c1_trap_keeps_hit",
                "c1_mret_keeps_hit",
                "c1_surviving_hit_real",
                "c1_trap_keeps_miss",
                "c1_mret_keeps_miss",
                "c1_surviving_hit_stale",
                "c1_stale_recovered",
                "c2_early_train",
                "c2_mstatus_keeps_btb",
                "c2_surviving_hit_stale",
                "c2_stale_recovered",
                "c3_inner_early_train",
                "c3_inner_btb_hit",
                "c3_walk_past",
                "c4_inv_while_valid",
                "c4_cleared_after_inv",
                "c5_backing_hit_on_jalr",
                "c5_clear_after_hit",
                "c5_clear_finished",
                "c5_addi_without_hit",
                "c5_jalr_recovered",
            ),
            0,
        )

    def _btb_valid(self, pc: int) -> int:
        bank = self.btb.btb_valid[(pc >> 2) & 1]
        return int(bank[(pc >> 3) % len(bank)].value)

    async def run(self) -> None:
        """Sample the core each clock and count the reach events of every case."""
        s = self.sym
        va_branch_pc = s["fbc_page_alu"] + 0x10
        ddr_site = s["fbc_ddr_buf"] + 4
        ddr_tgt_old = s["fbc_ddr_buf"] + 12
        ddr_tgt_new = s["fbc_ddr_buf"] + 8
        # The last cycle's BTB invalidation and clearing walk, None after reset.
        last_btb_inv: int | None = None
        last_sweep = 0
        while True:
            await RisingEdge(cpu_clock(self.dut))
            await ReadOnly()
            if not int(self.dut.i_rst_n.value) or int(self.cpu.rst_self.value):
                last_btb_inv = None
                continue

            em = int(self.cpu.early_mispredict_active.value)
            em_pc = int(self.cpu.early_mispredict_pc.value)
            em_tgt = int(self.cpu.early_mispredict_redirect_pc.value)
            trap = int(self.cpu.trap_taken_reg.value)
            mret = int(self.cpu.mret_taken_reg.value)
            fence_flush = int(self.cpu.o_fence_i_flush.value)
            btb_inv = int(self.cpu.btb_invalidate.value)
            f0_pc = int(self.ifs.pc.value)
            f0_fire = (
                int(self.ifs.f0_launch.value) or int(self.ifs.f1_collapsed_accept.value)
            ) and int(self.ifs.f0_btb_valid.value)
            btb_hit_pc = (f0_pc & ~3) + 2 * int(self.ifs.btb_taken_pos.value)
            btb_tgt = int(self.ifs.f0_btb_eff_target.value)
            # Observe retirement without inserting instructions into the
            # software's original cycle-measurement interval or its layout.
            for commit in self.commit_packets:
                raw = commit.read()
                if raw is None or not commit.field(raw, "valid"):
                    continue
                pc = commit.field(raw, "pc")
                for case, symbol, mret_count in (
                    ("hit", "fbc_mh_jalr", "c1_mret_keeps_hit"),
                    ("stale", "fbc_mm_jalr", "c1_mret_keeps_miss"),
                ):
                    if self.counts[mret_count] and pc == s[symbol]:
                        self.retired_cases[case].append(
                            commit.field(raw, "misprediction")
                        )
            f1_btb_pc = (int(self.ifs.f1_win_pc.value) & ~3) + 2 * int(
                self.ifs.f1_btb_pos.value
            )
            f1_walk_past = int(self.ifs.f1_false_btb.value) or (
                int(self.ifs.f1_collapsed_accept.value)
                and int(self.ifs.f0_btb_valid.value)
                and not int(self.ifs.f1_btb_ok.value)
            )

            # Case 1: M->M trap and mret survival (hit body and miss body)
            if em and em_pc == s["fbc_mh_jalr"] and em_tgt == s["fbc_mh_real"]:
                self.counts["c1_early_train_hit"] += 1
            if em and em_pc == s["fbc_mm_jalr"] and em_tgt == s["fbc_mm_stale"]:
                self.counts["c1_early_train_miss"] += 1
            if (
                self.counts["c1_early_train_hit"]
                and not self.counts["c1_surviving_hit_real"]
            ):
                if trap and not btb_inv and self._btb_valid(s["fbc_mh_jalr"]):
                    self.counts["c1_trap_keeps_hit"] += 1
                if (
                    self.counts["c1_trap_keeps_hit"]
                    and mret
                    and not btb_inv
                    and self._btb_valid(s["fbc_mh_jalr"])
                ):
                    self.counts["c1_mret_keeps_hit"] += 1
            if (
                self.counts["c1_mret_keeps_hit"]
                and f0_fire
                and btb_hit_pc == s["fbc_mh_jalr"]
                and btb_tgt == s["fbc_mh_real"]
            ):
                self.counts["c1_surviving_hit_real"] += 1
            if (
                self.counts["c1_early_train_miss"]
                and not self.counts["c1_surviving_hit_stale"]
            ):
                if trap and not btb_inv and self._btb_valid(s["fbc_mm_jalr"]):
                    self.counts["c1_trap_keeps_miss"] += 1
                if (
                    self.counts["c1_trap_keeps_miss"]
                    and mret
                    and not btb_inv
                    and self._btb_valid(s["fbc_mm_jalr"])
                ):
                    self.counts["c1_mret_keeps_miss"] += 1
            if (
                self.counts["c1_mret_keeps_miss"]
                and f0_fire
                and btb_hit_pc == s["fbc_mm_jalr"]
                and btb_tgt == s["fbc_mm_stale"]
            ):
                self.counts["c1_surviving_hit_stale"] += 1
            if (
                self.counts["c1_surviving_hit_stale"]
                and em
                and em_pc == s["fbc_mm_jalr"]
                and em_tgt == s["fbc_mm_real"]
            ):
                self.counts["c1_stale_recovered"] += 1

            # Case 2: same-side mstatus write survival
            if em and em_pc == s["fbc_ms_jalr"] and em_tgt == s["fbc_ms_stale"]:
                self.counts["c2_early_train"] += 1
            if (
                self.counts["c2_early_train"]
                and not self.counts["c2_surviving_hit_stale"]
                and fence_flush
                and not btb_inv
                and self._btb_valid(s["fbc_ms_jalr"])
            ):
                self.counts["c2_mstatus_keeps_btb"] += 1
            if (
                self.counts["c2_mstatus_keeps_btb"]
                and f0_fire
                and btb_hit_pc == s["fbc_ms_jalr"]
                and btb_tgt == s["fbc_ms_stale"]
            ):
                self.counts["c2_surviving_hit_stale"] += 1
            if (
                self.counts["c2_surviving_hit_stale"]
                and em
                and em_pc == s["fbc_ms_jalr"]
                and em_tgt == s["fbc_ms_real"]
            ):
                self.counts["c2_stale_recovered"] += 1

            # Case 3: flushed interior halfword walk-past
            if em and em_pc == s["fbc_inner_p"] and em_tgt == s["fbc_inner_mid"]:
                self.counts["c3_inner_early_train"] += 1
            if (
                self.counts["c3_inner_early_train"]
                and f0_fire
                and btb_hit_pc == s["fbc_inner_p"]
                and btb_tgt == s["fbc_inner_mid"]
            ):
                self.counts["c3_inner_btb_hit"] += 1
            if (
                self.counts["c3_inner_btb_hit"]
                and f1_walk_past
                and f1_btb_pc == s["fbc_inner_p"]
            ):
                self.counts["c3_walk_past"] += 1

            # Case 4: Sv39 SFENCE.VMA and satp BTB clear (both clear a valid entry)
            va_valid = self._btb_valid(va_branch_pc)
            if self._await_c4_clear and not va_valid:
                self.counts["c4_cleared_after_inv"] += 1
                self._await_c4_clear = False
            if (
                btb_inv
                and va_valid
                and int(self.cpu.csr_fetch_translation_active.value)
            ):
                self.counts["c4_inv_while_valid"] += 1
                self._await_c4_clear = True

            # Every invalidation, and nothing else after reset, starts a walk.
            sweep = int(self.backing.sweep_active.value)
            if last_btb_inv is not None:
                assert sweep or not last_btb_inv, "BTB invalidation started no walk"
                assert last_sweep or not sweep or last_btb_inv, (
                    "a backing-BTB clear started without a BTB invalidation"
                )
            if self._c5_clearing and last_sweep and not sweep:
                self.counts["c5_clear_finished"] += 1
                self._c5_clearing = False
            last_btb_inv, last_sweep = btb_inv, sweep

            # Case 5: FENCE.I clears the backing entry of a rewritten JALR. The
            # program waits out each walk, so a miss is not the walk's own mask.
            # PD's redirect belongs to a packet from an earlier cycle than the
            # ones IF serves in this one, so check it before reading those.
            # ITTAGE keeps its entries, and its target wins in PD when the
            # backing BTB hits too, so such a redirect says nothing about the
            # backing entry.
            if (
                not int(self.pd.pd_itt_target_select_r.value)
                and (
                    int(self.pd.pd_backing_redirect_r.value)
                    or int(self.pd.pd_backing_redirect_2_r.value)
                )
                and int(self.pd.o_pd_redirect_target.value) == ddr_tgt_old
            ):
                assert self._c5_trained or self._c5_insn == self._JALR_T0_12, (
                    "a cleared backing entry redirected PD"
                )
            bbtb_hits = int(self.ifs.o_backing_hit.value)
            for slot, pkt in enumerate(self.fetch_packets):
                raw = pkt.read()
                if (
                    raw is None
                    or pkt.field(raw, "sel_nop")
                    or pkt.field(raw, "program_counter") != ddr_site
                ):
                    continue
                self._c5_insn = pkt.field(raw, "effective_instr")
                hit = bool(bbtb_hits & (1 << slot))
                if self._c5_insn == self._JALR_T0_12 and hit:
                    self.counts["c5_backing_hit_on_jalr"] += 1
                    self._c5_trained = True
                elif self._c5_insn == self._ADDI_A0_1 and not self._c5_trained:
                    assert not hit, "a cleared backing entry hit on the addi"
                    self.counts["c5_addi_without_hit"] += not sweep
            if self._c5_trained and btb_inv:
                self.counts["c5_clear_after_hit"] += 1
                self._c5_trained = False
                self._c5_clearing = True
            if (
                self._c5_insn == self._JALR_T0_8
                and not sweep
                and em
                and em_pc == ddr_site
                and em_tgt == ddr_tgt_new
            ):
                self.counts["c5_jalr_recovered"] += 1

    def verify(self, run_number: int) -> None:
        """Fail unless every reach event occurred its required number of times."""
        mins = {
            "c4_inv_while_valid": 2,
            "c4_cleared_after_inv": 2,
            "c5_clear_after_hit": 2,
            "c5_clear_finished": 2,
        }
        summary = " ".join(f"{k}={v}" for k, v in self.counts.items())
        cocotb.log.info(f"Run {run_number} fast_btb_contract reach: {summary}")
        missing = [
            f"{k}={v}<{mins.get(k, 1)}"
            for k, v in self.counts.items()
            if v < mins.get(k, 1)
        ]
        assert not missing, (
            f"fast_btb_contract_test run {run_number} missed reach events: "
            f"{', '.join(missing)}"
        )
        cocotb.log.info(
            "Run %d fast_btb_contract retired mispredictions: hit=%s stale=%s",
            run_number,
            self.retired_cases["hit"],
            self.retired_cases["stale"],
        )
        assert self.retired_cases == {"hit": [0], "stale": [1]}, (
            f"fast_btb_contract_test run {run_number} retired recovery counts: "
            f"{self.retired_cases}"
        )


class VectorConfigCoverage:
    """Check both immediate fields with a completed, unretired x19 producer."""

    def __init__(self, dut: Any) -> None:
        """Bind the two producer/consumer pairs in the linked program."""
        self.clock = cpu_clock(dut)
        self.cpu = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst
        self.rob = self.cpu.u_tomasulo.u_rob
        symbols = _load_symbol_ranges(
            [
                f"{op}_{role}"
                for op in ("vsetvli", "vsetivli")
                for role in ("producer", "consumer")
            ],
            "vec_vsetvl_test",
        )
        self.pairs = {
            symbols["vsetvli_consumer"][0]: (
                symbols["vsetvli_producer"][0],
                self.cpu.dbg_rs_dispatch_src2_ready,
            ),
            symbols["vsetivli_consumer"][0]: (
                symbols["vsetivli_producer"][0],
                self.cpu.dbg_rs_dispatch_src1_ready,
            ),
        }
        self.alloc = _PackedStruct(
            self.cpu.rob_alloc_req, ROB_ALLOC_REQ_FIELDS, "rob_alloc_req"
        )
        self.pending: dict[int, int] = {}
        self.seen: set[int] = set()

    def clear(self) -> None:
        """Start a new program run."""
        self.seen.clear()
        self.pending.clear()

    async def run(self) -> None:
        """Sample the dispatch packet before the accepting edge."""
        slots = (
            (self.rob.alloc_en, self.rob.tail_idx, self.cpu.rob_alloc_req),
            (self.rob.alloc_en_2, self.rob.tail_idx_2, self.cpu.rob_alloc_req_2),
        )
        producers = {pc for pc, _ in self.pairs.values()}
        while True:
            await FallingEdge(self.clock)
            if int(self.cpu.i_rst.value):
                continue
            for tag in self.pending.values():
                assert int(self.rob.rob_valid.value) & (1 << tag), (
                    "x19 retired before immediate dispatch"
                )
            for enable, tail, request in slots:
                if int(enable.value):
                    bits = int(request.value)
                    pc = self.alloc.field(bits, "pc")
                    if pc in producers:
                        assert self.alloc.field(bits, "dest_reg") == 19
                        self.pending[pc] = int(tail.value)
            if not self.pending or not int(self.cpu.dbg_rs_dispatch_valid.value):
                continue
            pc = int(self.cpu.dbg_rs_dispatch_pc.value)
            if pc not in self.pairs:
                continue
            producer, ready = self.pairs[pc]
            tag = self.pending.pop(producer)
            assert int(self.rob.rob_done.value) & (1 << tag), f"x19 not done at {pc:#x}"
            assert int(ready.value), f"immediate waited on x19 at {pc:#x}"
            self.seen.add(pc)

    def verify(self, run_number: int) -> None:
        """Require the two distinct dispatches in every run."""
        assert self.seen == self.pairs.keys(), (run_number, self.seen, self.pairs)


class CmoTimerCoverage:
    """Check for a timer interrupt arriving while a flush awaits the home."""

    def __init__(self, dut: Any) -> None:
        """Resolve the timer and the store queue issuing the flush."""
        self.dut = dut
        self.timer = dut.cpu_and_memory_subsystem.soc.mtip_registered
        self.sq = dut.cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_sq
        self.hits = 0

    def clear(self) -> None:
        """Start a new program run."""
        self.hits = 0

    async def run(self) -> None:
        """Sample only active edges of the timer interrupt."""
        while True:
            await RisingEdge(self.timer)
            await ReadOnly()
            if (
                int(self.dut.i_rst_n.value)
                and int(self.sq.cmo_state_q.value) == 2  # CmoWait
                and int(self.sq.cmo_kind_q.value) == 2  # CMO_FLUSH
            ):
                self.hits += 1

    def verify(self, run_number: int) -> None:
        """Require an actual overlap in each reset-to-pass interval."""
        assert self.hits, (
            f"run {run_number}: no timer arrival during an outstanding flush"
        )
        cocotb.log.info(f"run {run_number}: {self.hits} timer arrivals during a flush")


class FpuSquashCoverage:
    """Count actual wrong-path FLDs discarded by branch and JAL recovery."""

    def __init__(self, dut: Any) -> None:
        """Locate the two fall-through instructions and both decode slots."""
        cpu_top = dut.cpu_and_memory_subsystem.cpu
        self.cpu = cpu_top.hart.cpu_inst
        # Drive fall-through predictions even when direction tables are warm
        # across reset. The verification input covers the BTBs and ITTAGE.
        # Predecode can still steer from the bimodal and TAGE predictors.
        cpu_top.i_disable_branch_prediction.value = Force(1)
        fetch = self.cpu.if_stage_inst
        fetch.dir_taken_f0.value = Force(0)
        fetch.f1_tage_cov.value = Force(0)
        self.clock = cpu_clock(dut)
        labels = ["test1a_wrong_fld", "test1b_wrong_fld"]
        ranges = _load_symbol_ranges(labels, "fpu_assembly_test")
        self.sites = {ranges[label][0]: label for label in labels}
        self.slots = [
            _PackedStruct(self.cpu.decoded_packet, ID_TO_EX_FIELDS, "decoded_packet"),
            _PackedStruct(
                self.cpu.decoded_packet_2, ID_TO_EX_FIELDS, "decoded_packet_2"
            ),
        ]
        self.clear()

    def clear(self) -> None:
        """Require fresh coverage on every boot."""
        self.pending: set[int] = set()
        self.hits: Counter[int] = Counter()

    async def run(self) -> None:
        """Count a held decoded load once, and reject retirement on either lane."""
        cpu = self.cpu
        while True:
            await FallingEdge(self.clock)
            if int(cpu.i_rst.value):
                continue
            if int(cpu.dbg_pd_valid_q.value):
                for slot in self.slots:
                    packet = int(slot.handle.value)
                    pc = slot.field(packet, "program_counter")
                    if pc in self.sites and slot.field(packet, "is_real"):
                        assert (
                            slot.field(packet, "is_fp_load")
                            and slot.field(packet, "instruction") & 0x707F == 0x3007
                        ), self.sites[pc]
                        self.pending.add(pc)
            if int(cpu.flush_pipeline.value):
                self.hits.update(self.pending)
                self.pending.clear()
            for valid, retired in (
                (cpu.dbg_commit_valid, cpu.dbg_commit_pc),
                (cpu.dbg_commit_2_valid, cpu.dbg_commit_2_pc),
            ):
                if int(valid.value):
                    assert int(retired.value) not in self.sites, (
                        "wrong-path FLD retired"
                    )

    def verify(self, run_number: int) -> None:
        """Require a decoded wrong-path FLD at both sites on every boot."""
        counts = {label: self.hits[pc] for pc, label in self.sites.items()}
        cocotb.log.info("Run %d squashed FLDs: %s", run_number, counts)
        assert all(counts.values()), f"missing FLD squash: {counts}"


class WfiRecoveryWatch:
    """Wake the older WFI when the JAL and its fall-through WFI are in the ROB."""

    def __init__(self, dut: Any) -> None:
        """Use the program's linked target as the architectural resume-PC oracle."""
        assert NUM_RUNS > 0, "wfi_seed_recovery requires at least one program run"
        self.dut = dut
        cpu_top = dut.cpu_and_memory_subsystem.cpu
        # The platform ties the CPU's verification input low.
        cpu_top.i_disable_branch_prediction.value = Force(1)
        self.cpu = cpu_top.hart.cpu_inst
        # A mispredicted JAL launches its recovery from allocation
        # (riscv_pkg::EarlyJalRecovery), which would flush the fall-through
        # WFI before the older WFI wakes. Hold the staging request low so the
        # jump recovers at commit, the path this bench checks.
        self.cpu.jal_launch.value = Force(0)
        self.rob = self.cpu.u_tomasulo.u_rob
        symbols = _load_symbol_ranges(
            ["wfi_recovery_gate", "wfi_recovery_target"], "wfi_seed_recovery"
        )
        self.gate_pc = symbols["wfi_recovery_gate"][0]
        # The inline assembly uses four-byte instructions throughout the sequence.
        self.jal_pc = self.gate_pc + 4
        self.wfi_pc = self.jal_pc + 4
        self.target = symbols["wfi_recovery_target"][0]
        assert self.target != self.wfi_pc + 4, "WFI seed would equal the JAL target"
        self.clear()

    def clear(self) -> None:
        """Require a fresh wakeup and recovery after each reset."""
        self.wake_in_progress = False
        self.hits = 0

    async def run(self) -> None:
        """Sample between active edges and drive only the external interrupt pin."""
        cpu, rob = self.cpu, self.rob
        clock = cpu_clock(self.dut)
        while True:
            await FallingEdge(clock)
            if not int(self.dut.i_rst_n.value) or int(cpu.rst_self.value):
                continue
            if not int(cpu.head_valid.value):
                continue
            pc = int(cpu.rob_trap_pc.value)
            if pc == self.gate_pc and not self.wake_in_progress:
                assert int(cpu.i_disable_branch_prediction.value)
                assert int(cpu.rob_head_is_wfi.value)
                assert not int(cpu.rob_trap_cause.value)
                assert not int(cpu.interrupt_pending.value), "older WFI woke early"
                slot = (int(rob.head_idx.value) + 2) % len(rob.rob_valid)
                live_wfis = int(rob.rob_valid.value) & int(rob.rob_f_is_wfi.value)
                if (
                    int(rob.head_next_valid.value)
                    and int(rob.head_next_pc.value) == self.jal_pc
                    and live_wfis & (1 << slot)
                ):
                    cocotb.log.info(
                        f"Waking WFI {pc:#x} with JAL {self.jal_pc:#x} "
                        f"and WFI {self.wfi_pc:#x} queued"
                    )
                    self.dut.i_external_interrupt.value = 1
                    self.wake_in_progress = True
            if pc == self.jal_pc and int(cpu.rob_commit_valid_raw.value):
                assert self.wake_in_progress, "JAL retired before both WFIs were queued"
                self.dut.i_external_interrupt.value = 0
                await self._check_recovery(clock)
                self.wake_in_progress = False

    async def _check_recovery(self, clock: Any) -> None:
        """Follow the JAL from retirement through the target's first retirement."""
        cpu = self.cpu
        await FallingEdge(clock)
        assert int(cpu.mispredict_recovery_pending.value), "JAL missed commit recovery"
        assert int(cpu.head_valid.value) and int(cpu.rob_head_is_wfi.value)
        assert int(cpu.rob_trap_pc.value) == self.wfi_pc
        assert not int(cpu.rob_trap_cause.value)
        assert not int(cpu.rob_commit_valid_raw.value)
        assert not int(cpu.rob_commit_2_valid_raw.value)
        assert not int(cpu.trap_or_xret_taken.value)
        assert int(cpu.interrupt_resume_pc.value) == self.target
        seed = int(cpu.wfi_resume_seed.value)
        slot = int(self.rob.head_idx.value)

        await FallingEdge(clock)
        assert int(self.rob.rob_valid.value) & (1 << slot) == 0, "WFI survived recovery"
        while True:
            resume = int(cpu.interrupt_resume_pc.value)
            assert resume == self.target, (
                f"interrupt resume PC {resume:#x}, expected JAL target {self.target:#x} "
                f"after wrong-path WFI {self.wfi_pc:#x} (seed={seed})"
            )
            assert not int(cpu.trap_or_xret_taken.value)
            if int(cpu.rob_commit_valid_raw.value):
                assert int(cpu.dbg_commit_pc.value) == self.target
                break
            await FallingEdge(clock)
        # Report any corrupted PC before checking its source.
        assert not seed, "wrong-path WFI selected the resume-PC seed"
        self.hits += 1

    def check_wake(self, run_number: int, max_cycles: int) -> None:
        """On timeout, distinguish a missing wake from a stall after the wake."""
        assert self.wake_in_progress or self.hits > 0, (
            f"Run {run_number} timed out after {max_cycles} cycles waiting to wake "
            f"WFI {self.gate_pc:#x} at the ROB head with direct JAL {self.jal_pc:#x} "
            f"and fall-through WFI {self.wfi_pc:#x} queued behind it"
        )

    def verify(self, run_number: int) -> None:
        """Require a checked wrong-path head in each reset-to-pass interval."""
        assert self.hits > 0, (
            f"run {run_number}: no wrong-path WFI reached the ROB head in recovery"
        )
        cocotb.log.info(
            f"run {run_number}: {self.hits} wrong-path WFI head(s) at {self.wfi_pc:#x}, "
            f"interrupt resume PC held at JAL target {self.target:#x}"
        )


class DelayedBranchFetchCoverage:
    """Require real fetch fuzz and a predicted-target wait in each reset run.

    The AXI provider retains its owed window through a response gap. Unlike
    the former fixed-latency BRAM path, a gap need not produce a stale window
    or a served-window resteer. The IF-stage directed tests inject that stale
    window explicitly and check its rejection and retry.
    """

    def __init__(self, dut: Any) -> None:
        """Resolve passive observation points; never drive pipeline state."""
        self.dut = dut
        cpu = "cpu_and_memory_subsystem.cpu.hart.cpu_inst"
        stage = f"{cpu}.if_stage_inst"
        pcc = f"{stage}.pc_controller_inst"
        soc = "cpu_and_memory_subsystem.soc"
        paths = {
            "reset": f"{cpu}.rst_self",
            "local_state": f"{soc}.local_state_q",
            "instruction": f"{soc}.local_read_instruction_q",
            "instr_valid": f"{stage}.i_instr_valid",
            "pc": f"{stage}.pc",
            "f1_win_pc": f"{stage}.f1_win_pc",
            "next_pc": f"{pcc}.next_pc",
            "f0_launch": f"{stage}.f0_launch",
            "f1_accept": f"{stage}.f1_accept",
            "f1_collapsed": f"{stage}.f1_collapsed_accept",
            "btb_steer": f"{stage}.f0_btb_steer_now",
            "span_fire": f"{stage}.f0_span_btb_fire",
            "any_redirect": f"{stage}.any_redirect",
            "resteer": f"{stage}.f1_resteer",
        }
        self.signals = {name: _get_signal(dut, path) for name, path in paths.items()}
        _require_signals("delayed branch-target coverage", self.signals)
        self.clear()

    def clear(self) -> None:
        """Start independent coverage counts for the next program run."""
        self.fuzz_waits = 0
        self.target_waits = 0
        self.resteers = 0
        self.was_waiting = False
        self._pending_target_pc: int | None = None

    async def run(self) -> None:
        """Count delayed AXI instruction completions and held predictions."""
        s = self.signals
        while True:
            await RisingEdge(self.dut.i_clk)
            await ReadOnly()
            if _read_bool(s["reset"]):
                self.was_waiting = False
                self._pending_target_pc = None
                continue
            waiting = _read_int(s["local_state"]) == 2 and _read_bool(s["instruction"])
            # State 2 normally lasts one cycle. A second consecutive cycle
            # proves the instruction completion was held by the fuzz gate;
            # merely seeing an LFSR value would also count with fuzz disabled.
            if waiting and self.was_waiting:
                self.fuzz_waits += 1
            self.was_waiting = bool(waiting)
            instr_valid = _read_bool(s["instr_valid"])
            pc = _read_int(s["pc"]) or 0
            f1_win_pc = _read_int(s["f1_win_pc"]) or 0
            if self._pending_target_pc is not None:
                if not instr_valid and (
                    pc == self._pending_target_pc
                    or f1_win_pc == self._pending_target_pc
                ):
                    self.target_waits += 1
                if (
                    _read_bool(s["any_redirect"])
                    or _read_bool(s["resteer"])
                    or (
                        (_read_bool(s["f1_accept"]) or _read_bool(s["f1_collapsed"]))
                        and f1_win_pc == self._pending_target_pc
                    )
                ):
                    self._pending_target_pc = None
            if (_read_bool(s["f0_launch"]) or _read_bool(s["f1_collapsed"])) and (
                _read_bool(s["btb_steer"]) or _read_bool(s["span_fire"])
            ):
                self._pending_target_pc = _read_int(s["next_pc"])
            if _read_bool(s["resteer"]):
                self.resteers += 1

    def verify(self, run_number: int) -> None:
        """Require the timing condition as well as the program's checksums."""
        cocotb.log.info(
            f"Run {run_number} fetch coverage: AXI fuzz waits={self.fuzz_waits}, "
            f"predicted-target waits={self.target_waits}, resteers={self.resteers}"
        )
        assert self.fuzz_waits > 0, "no AXI instruction completion was delayed by fuzz"
        assert self.target_waits > 0, "no predicted branch target waited for fetch"


class OddHalfwordPredictionCoverage:
    """Check odd-halfword front-end prediction invariants on odd_halfword_pred_test.

    Require odd-halfword slot-1 BTB predictions, +4 odd-target handoffs,
    second-word fault RAS vetoes, and overlapping stale-pending drops on each
    reset run.
    """

    def __init__(self, dut: Any) -> None:
        """Resolve passive observation points by explicit path; never drive state."""
        self.dut = dut
        cpu = "cpu_and_memory_subsystem.cpu.hart.cpu_inst"
        stage = f"{cpu}.if_stage_inst"
        paths = {
            "reset": f"{cpu}.rst_self",
            "stall": f"{cpu}.dbg_pipeline_stall",
            "f0_launch": f"{stage}.f0_launch",
            "f1_collapsed": f"{stage}.f1_collapsed_accept",
            "f0_btb_valid": f"{stage}.f0_btb_valid",
            "f0_btb_steer": f"{stage}.f0_btb_steer_now",
            "f0_btb_target": f"{stage}.f0_btb_eff_target",
            "btb_pos": f"{stage}.btb_taken_pos",
            "btb_compressed": f"{stage}.btb_compressed",
            "btb_is_call": f"{stage}.btb_is_call",
            "f1_btb_ok": f"{stage}.f1_btb_ok",
            "f1_btb_fault": f"{stage}.f1_btb_fault",
            "f1_false_btb": f"{stage}.f1_false_btb",
            "f1_short_win": f"{stage}.f1_short_win",
            "f1_fault0_eff": f"{stage}.f1_fault0_eff",
            "f1_resteer": f"{stage}.f1_resteer",
            "f0_span_fault_veto": f"{stage}.f0_span_fault_veto",
            "f1_span_tail_fault": f"{stage}.f1_span_tail_fault",
            "f1_ras_restore_comb": f"{stage}.f1_ras_restore_comb",
            "ras_restore_q": f"{stage}.ras_restore_q",
            "ras_push": f"{stage}.f0_ras_push",
            "ras_pop": f"{stage}.f0_ras_pop",
            "s1_valid": f"{stage}.s1_valid",
            "s1_pc": f"{stage}.s1_pc",
            "s1_comp": f"{stage}.s1_comp",
            "s1_fault": f"{stage}.s1_fault",
            "s1_fault_hi": f"{stage}.s1_fault_hi",
            "s1_btb_taken": f"{stage}.s1_btb_taken",
        }
        self.signals = {name: _get_signal(dut, path) for name, path in paths.items()}
        _require_signals("odd-halfword prediction coverage", self.signals)
        self.clear()

    def clear(self) -> None:
        """Start independent coverage counts for the next program run."""
        self.odd_slot1_native_btb = 0
        self.odd_slot1_native_call = 0
        self.even_to_odd_plus4_native_target = 0
        self.fault_vetoed_btb_pred = 0
        self.short_window_vetoes = 0
        self.stale_pending_drops = 0
        self._armed_odd_target: int | None = None
        self._expect_ras_restore_q = False

    async def run(self) -> None:
        """Count front-end odd-halfword prediction and fault-veto events."""
        s = self.signals
        clk = cpu_clock(self.dut)
        while True:
            await RisingEdge(clk)
            await ReadOnly()
            if _read_bool(s["reset"]):
                self._armed_odd_target = None
                self._expect_ras_restore_q = False
                continue
            if self._expect_ras_restore_q:
                assert _read_bool(s["ras_restore_q"]), (
                    "fault-vetoed BTB prediction did not latch ras_restore_q"
                )
                self._expect_ras_restore_q = False
            f0_fire = _read_bool(s["f0_launch"]) or _read_bool(s["f1_collapsed"])
            btb_pos = _read_int(s["btb_pos"]) or 0
            if (
                f0_fire
                and _read_bool(s["f0_btb_valid"])
                and (btb_pos & 1) != 0
                and not _read_bool(s["btb_compressed"])
            ):
                self.odd_slot1_native_btb += 1
                if _read_bool(s["btb_is_call"]):
                    self.odd_slot1_native_call += 1

            f0_target = _read_int(s["f0_btb_target"]) or 0
            if f0_fire and _read_bool(s["f0_btb_steer"]) and (f0_target & 0x2) != 0:
                self._armed_odd_target = f0_target
            if (
                self._armed_odd_target is not None
                and _read_bool(s["s1_valid"])
                and not _read_bool(s["stall"])
                and (_read_int(s["s1_pc"]) or 0) == self._armed_odd_target
            ):
                if not _read_bool(s["s1_comp"]):
                    self.even_to_odd_plus4_native_target += 1
                self._armed_odd_target = None

            if _read_bool(s["s1_valid"]) and _read_bool(s["s1_fault"]):
                assert not _read_bool(s["s1_btb_taken"]), (
                    "faulted slot-1 packet carried a taken BTB prediction"
                )

            # A short window (the last word of a fetch line) vetoes fast-BTB
            # predictions into word 1 through f1_btb_fault; that word is valid
            # code and the next window does not fault, so F0 may update the RAS
            # for the next window. Only a word-0 fault is a real fault there.
            short_only = _read_bool(s["f1_short_win"]) and not _read_bool(
                s["f1_fault0_eff"]
            )
            if (
                _read_bool(s["f1_false_btb"])
                and _read_bool(s["f1_btb_fault"])
                and short_only
            ):
                if _read_bool(s["f1_resteer"]):
                    assert _read_bool(s["f1_ras_restore_comb"]), (
                        "short-window BTB veto resteered without a RAS restore"
                    )
                    assert not _read_bool(s["ras_push"]) and not _read_bool(
                        s["ras_pop"]
                    ), "short-window BTB veto resteer updated the RAS"
                self.short_window_vetoes += 1
            fault_veto = (
                (
                    _read_bool(s["f1_false_btb"])
                    and _read_bool(s["f1_btb_fault"])
                    and not short_only
                )
                or _read_bool(s["f1_span_tail_fault"])
                or (f0_fire and _read_bool(s["f0_span_fault_veto"]))
            )
            if fault_veto:
                assert not _read_bool(s["ras_push"]) and not _read_bool(s["ras_pop"]), (
                    "faulted packet with BTB prediction updated the RAS"
                )
                if not (f0_fire and _read_bool(s["f0_span_fault_veto"])):
                    assert _read_bool(s["f1_ras_restore_comb"]), (
                        "fault-vetoed BTB prediction did not request a RAS restore"
                    )
                    self._expect_ras_restore_q = True
                self.fault_vetoed_btb_pred += 1

            walk_past = _read_bool(s["f1_false_btb"]) or (
                _read_bool(s["f1_collapsed"])
                and _read_bool(s["f0_btb_valid"])
                and not _read_bool(s["f1_btb_ok"])
            )
            if walk_past and not _read_bool(s["f1_btb_fault"]):
                self.stale_pending_drops += 1

    def verify(self, run_number: int) -> None:
        """Require every odd-halfword front-end path to fire on each reset run."""
        cocotb.log.info(
            f"Run {run_number} odd-halfword prediction coverage: "
            f"odd_slot1_native_btb={self.odd_slot1_native_btb}, "
            f"odd_slot1_native_call={self.odd_slot1_native_call}, "
            f"even_to_odd_plus4_native_target={self.even_to_odd_plus4_native_target}, "
            f"fault_vetoed_btb_pred={self.fault_vetoed_btb_pred}, "
            f"short_window_vetoes={self.short_window_vetoes}, "
            f"stale_pending_drops={self.stale_pending_drops}"
        )
        assert self.odd_slot1_native_btb > 0, (
            "no slot-1 native 32-bit fast-BTB prediction fired at an odd halfword"
        )
        assert self.odd_slot1_native_call > 0, (
            "no slot-1 native 32-bit call fast-BTB prediction fired at an odd halfword"
        )
        assert self.even_to_odd_plus4_native_target > 0, (
            "no non-crossing handoff to an odd 32-bit target stepped o_pc to target+4"
        )
        assert self.fault_vetoed_btb_pred > 0, (
            "no spanning second-word fetch fault vetoed a predicted slot-1 packet"
        )
        assert self.stale_pending_drops > 0, (
            "no overlapping 32-bit predecessor dropped a pending odd-PC prediction"
        )


async def wedge_monitor(dut: Any, uart_monitor: "UartMonitor | None") -> None:
    """Sample trap, MRET, flush, IRQ, and store-drain state to debug a hang.

    Enabled with FROST_WEDGE_MONITOR=1. Samples the state every clock and
    emits an aggregated snapshot every FROST_WEDGE_DUMP_INTERVAL cycles
    (default 2000). It also logs a one-shot "STALL DETECTED" banner once UART
    output stops advancing for FROST_WEDGE_STALL_CYCLES cycles (default 20000),
    and it stops logging after FROST_WEDGE_POST_STALL_DUMPS (default 16)
    snapshots taken while UART is stalled (the simulation keeps running to the
    cycle cap).

    Taps whose signals do not resolve read as 0 (1-bit) or print as None
    (multi-bit), and the armed log line names the missing bool_sig and val_sig
    taps. The monitor drives no signals.
    """
    dump_interval = int(os.environ.get("FROST_WEDGE_DUMP_INTERVAL", "2000"))
    stall_cycles = int(os.environ.get("FROST_WEDGE_STALL_CYCLES", "20000"))
    post_stall_dump_limit = int(os.environ.get("FROST_WEDGE_POST_STALL_DUMPS", "16"))

    def g(path: str) -> Any:
        return _get_signal(dut, path)

    cpu = "cpu_and_memory_subsystem.cpu.hart.cpu_inst"
    mem = "cpu_and_memory_subsystem.soc"

    # 1-bit signals: aggregated as cycles-high + 0->1 edge counts per interval.
    bool_sig = {
        "trap_taken": g(f"{cpu}.trap_taken"),
        "trap_taken_reg": _first_signal(
            dut, [f"{cpu}.trap_taken_reg", f"{cpu}.dbg_trap_taken_q"]
        ),
        "mret_taken": g(f"{cpu}.mret_taken"),
        "mret_taken_reg": g(f"{cpu}.mret_taken_reg"),
        "flush_all": g(f"{cpu}.flush_all"),
        "flush_en": g(f"{cpu}.flush_en"),
        "trap_pending": g(f"{cpu}.trap_pending"),
        "mret_start": g(f"{cpu}.mret_start"),
        "trap_drain_wait": g(f"{cpu}.trap_drain_wait"),
        "sq_committed_empty": g(f"{cpu}.sq_committed_empty"),
        "commit_hold_q": g(f"{cpu}.trap_mret_commit_hold_q"),
        "mispredict_recovery_pending": g(f"{cpu}.mispredict_recovery_pending"),
        "interrupt_pending": g(f"{cpu}.interrupt_pending"),
        "csr_mstatus_mie_direct": g(f"{cpu}.csr_mstatus_mie_direct"),
        "rob_head_is_wfi": g(f"{cpu}.rob_head_is_wfi"),
        "head_valid": g(f"{cpu}.head_valid"),
        "dbg_commit_valid": g(f"{cpu}.dbg_commit_valid"),
        # CLINT / store-drain taps live in the cpu_and_mem parent scope.
        "mtip_registered": g(f"{mem}.mtip_registered"),
        "mtip_comparison": g(f"{mem}.mtip_comparison"),
        "mtimecmp_write_pulse": g(f"{mem}.mtimecmp_write_pulse"),
        "cached_write_inflight": g(
            "cpu_and_memory_subsystem.cpu.hart.data_memory_cached_write_inflight"
        ),
    }
    # Load-address taps: show which addresses the core reads while it spins,
    # which separates a clobbered base register from a lost store.
    mem_addr_sig = g(f"{cpu}.o_data_mem_addr")
    mem_rd_en_sig = g(f"{cpu}.o_data_mem_read_enable")
    mem_cached_rd_en_sig = g(f"{cpu}.o_data_mem_cached_read_enable")

    # Multi-bit signals: sampled at dump time (steady-state snapshot value).
    val_sig = {
        "dbg_commit_pc": g(f"{cpu}.dbg_commit_pc"),
        "head_pc": g(f"{cpu}.u_tomasulo.u_rob.head_pc"),
        "head_idx": g(f"{cpu}.u_tomasulo.u_rob.head_idx"),
        "sq_count": g(f"{cpu}.sq_count"),
        "rob_count": g(f"{cpu}.rob_count"),
        "csr_priv": g(f"{cpu}.csr_priv"),
        "csr_mstatus": g(f"{cpu}.csr_mstatus"),
        "csr_mie": g(f"{cpu}.csr_mie"),
        "csr_mepc": g(f"{cpu}.csr_mepc"),
        "resume_pc": _first_signal(
            dut,
            [f"{cpu}.dbg_interrupt_resume_pc", f"{cpu}.interrupt_resume_pc"],
        ),
        "o_pc": g(f"{cpu}.o_pc"),
        "mtime": g(f"{mem}.mtime"),
        "mtimecmp": g(f"{mem}.mtimecmp"),
    }

    missing = sorted(k for k, v in {**bool_sig, **val_sig}.items() if v is None)
    cocotb.log.info(
        f"WEDGE monitor armed: dump_interval={dump_interval} "
        f"stall_cycles={stall_cycles} post_stall_dumps={post_stall_dump_limit} "
        f"missing_taps={missing}"
    )

    bool_keys = list(bool_sig.keys())
    hi = {k: 0 for k in bool_keys}
    edges = {k: 0 for k in bool_keys}
    prev = {k: 0 for k in bool_keys}
    head_pc_ctr: Counter[int] = Counter()
    commit_pc_ctr: Counter[int] = Counter()
    read_addr_ctr: Counter[int] = Counter()
    commit_count = 0
    interval_start = 0

    def hx(name: str) -> str:
        v = _read_int(val_sig.get(name))
        return "None" if v is None else f"0x{v:08x}"

    def hx64(name: str) -> str:
        v = _read_int(val_sig.get(name))
        return "None" if v is None else f"0x{v:016x}"

    def iv(name: str) -> str:
        v = _read_int(val_sig.get(name))
        return "None" if v is None else str(v)

    def topn(ctr: Counter[int], n: int = 5) -> str:
        if not ctr:
            return "{}"
        return "{" + ", ".join(f"0x{pc:08x}:{c}" for pc, c in ctr.most_common(n)) + "}"

    def emit(mc: int, length: int, stalled: bool, uart_len: int) -> None:
        committed_pending = length - hi["sq_committed_empty"]
        cocotb.log.info(
            f"WEDGE mc={mc} ilen={length} stalled={stalled} uart_len={uart_len}\n"
            f"  COMMIT: valid_cyc={hi['dbg_commit_valid']} commits={commit_count} "
            f"distinct_pc={len(commit_pc_ctr)} top={topn(commit_pc_ctr)} o_pc={hx('o_pc')}\n"
            f"  HEAD: head_valid_cyc={hi['head_valid']} distinct_head_pc={len(head_pc_ctr)} "
            f"top={topn(head_pc_ctr)} head_idx={iv('head_idx')} wfi_cyc={hi['rob_head_is_wfi']} "
            f"rob_count={iv('rob_count')} sq_count={iv('sq_count')}\n"
            f"  LOAD: read_addrs={topn(read_addr_ctr)}\n"
            f"  FLUSH: flush_all_hi={hi['flush_all']} flush_en_hi={hi['flush_en']} "
            f"trap_taken(hi={hi['trap_taken']},edges={edges['trap_taken']}) "
            f"trap_taken_reg_hi={hi['trap_taken_reg']} "
            f"mret_taken(hi={hi['mret_taken']},edges={edges['mret_taken']}) "
            f"mret_taken_reg_hi={hi['mret_taken_reg']} "
            f"mispred_recov_hi={hi['mispredict_recovery_pending']}\n"
            f"  GATE: trap_pending_hi={hi['trap_pending']} mret_start_hi={hi['mret_start']} "
            f"drain_wait_hi={hi['trap_drain_wait']} commit_hold_hi={hi['commit_hold_q']} "
            f"sq_committed_pending_cyc={committed_pending} "
            f"cached_inflight_hi={hi['cached_write_inflight']}\n"
            f"  IRQ: int_pending_hi={hi['interrupt_pending']} mtip_reg_hi={hi['mtip_registered']} "
            f"mtip_cmp_hi={hi['mtip_comparison']} mtimecmp_writes={hi['mtimecmp_write_pulse']} "
            f"mtime={hx64('mtime')} mtimecmp={hx64('mtimecmp')}\n"
            f"  CSR: priv={iv('csr_priv')} mstatus={hx('csr_mstatus')} mie={hx('csr_mie')} "
            f"mstatus_mie_hi={hi['csr_mstatus_mie_direct']} mepc={hx('csr_mepc')} "
            f"resume_pc={hx('resume_pc')}"
        )

    def reset_interval(mc: int) -> None:
        nonlocal commit_count, interval_start
        for k in bool_keys:
            hi[k] = 0
            edges[k] = 0
        head_pc_ctr.clear()
        commit_pc_ctr.clear()
        read_addr_ctr.clear()
        commit_count = 0
        interval_start = mc

    mc = 0
    last_uart_len = 0
    last_uart_change = 0
    stall_announced = False
    post_stall_dumps = 0

    while True:
        await RisingEdge(dut.i_clk)
        mc += 1
        for k in bool_keys:
            raw = _read_int(bool_sig[k])
            v = 1 if raw else 0
            hi[k] += v
            if v and not prev[k]:
                edges[k] += 1
            prev[k] = v
        if prev["head_valid"] and len(head_pc_ctr) < 256:
            hp = _read_int(val_sig["head_pc"])
            if hp is not None:
                head_pc_ctr[hp] += 1
        if prev["dbg_commit_valid"]:
            cp = _read_int(val_sig["dbg_commit_pc"])
            if cp is not None:
                commit_count += 1
                if len(commit_pc_ctr) < 256:
                    commit_pc_ctr[cp] += 1
        rd = _read_int(mem_rd_en_sig)
        crd = _read_int(mem_cached_rd_en_sig)
        if (rd or crd) and len(read_addr_ctr) < 256:
            ra = _read_int(mem_addr_sig)
            if ra is not None:
                read_addr_ctr[ra] += 1

        uart_len = len(uart_monitor.get_output()) if uart_monitor is not None else 0
        if uart_len != last_uart_len:
            last_uart_len = uart_len
            last_uart_change = mc
        stalled = (mc - last_uart_change) >= stall_cycles
        if stalled and not stall_announced:
            cocotb.log.info(
                f"WEDGE STALL DETECTED at mc={mc}: no UART progress for "
                f"{stall_cycles} cycles (uart_len={uart_len})"
            )
            stall_announced = True

        if mc % dump_interval == 0:
            emit(mc, mc - interval_start, stalled, uart_len)
            if stalled:
                post_stall_dumps += 1
                if post_stall_dumps >= post_stall_dump_limit:
                    cocotb.log.info(
                        "WEDGE monitor: post-stall snapshot budget reached; "
                        "stopping further logging (sim continues to cap)."
                    )
                    return
            reset_interval(mc)


class UartRxDriver:
    """Drive UART RX serial input to the DUT (8N1)."""

    def __init__(self, dut: Any) -> None:
        """Initialize UART RX driver."""
        self.dut = dut
        if not hasattr(dut, "i_uart_rx"):
            raise RuntimeError("UART RX signal not found on DUT")
        if not hasattr(dut, "i_clk_div4"):
            raise RuntimeError("UART RX driver requires i_clk_div4 on DUT")
        self.bit_cycles = self._compute_bit_cycles()
        # Idle high
        self.dut.i_uart_rx.value = 1

    def _compute_bit_cycles(self) -> int:
        """Return uart_rx's i_clk_div4 cycles per bit."""
        bit_cycles = _uart_bit_cycles(self.dut)
        cocotb.log.info(f"UartRxDriver: bit_cycles={bit_cycles}")
        return bit_cycles

    async def _wait_cycles(self, cycles: int) -> None:
        """Wait for a number of i_clk_div4 cycles."""
        for _ in range(cycles):
            await RisingEdge(self.dut.i_clk_div4)

    async def _wait_bit_edges(self, cycles: int) -> None:
        """Wait bit-time cycles using the non-sampling edge for UART transitions."""
        for _ in range(cycles):
            await FallingEdge(self.dut.i_clk_div4)

    async def send_byte(self, value: int) -> None:
        """Send a single byte over UART RX (LSB first)."""
        await FallingEdge(self.dut.i_clk_div4)
        # Start bit
        self.dut.i_uart_rx.value = 0
        await self._wait_bit_edges(self.bit_cycles)
        # Data bits
        for bit in range(UART_DATA_BITS):
            self.dut.i_uart_rx.value = (value >> bit) & 0x1
            await self._wait_bit_edges(self.bit_cycles)
        # Stop bit
        self.dut.i_uart_rx.value = 1
        await self._wait_bit_edges(self.bit_cycles)

    async def send(self, data: bytes, inter_byte_cycles: int = 0) -> None:
        """Send a byte string over UART RX."""
        # Hold the line idle for four bit times first so the receiver can
        # resynchronize after any glitch.
        self.dut.i_uart_rx.value = 1
        await self._wait_cycles(self.bit_cycles * 4)
        for byte in data:
            await self.send_byte(byte)
            if inter_byte_cycles > 0:
                await self._wait_cycles(inter_byte_cycles)

    async def send_break(self, low_bits: float, mark_bits: int) -> None:
        """Hold RX low for the requested bit times, then return to mark."""
        await FallingEdge(self.dut.i_clk_div4)
        self.dut.i_uart_rx.value = 0
        await self._wait_bit_edges(round(low_bits * self.bit_cycles))
        self.dut.i_uart_rx.value = 1
        await self._wait_bit_edges(mark_bits * self.bit_cycles)

    async def send_rx_probe(self, prolonged: bool) -> None:
        """Drive a break or a valid control frame during uart_echo's RX window."""
        await self._wait_bit_edges(3 * self.bit_cycles)
        if prolonged:
            await self.send_break(10.25, 12)
        else:
            await self.send_byte(0xA5)
            await self._wait_bit_edges(2 * self.bit_cycles)


async def wait_for_uart_text(
    dut: Any,
    uart_monitor: UartMonitor,
    text: str,
    max_cycles: int,
    start_index: int = 0,
) -> None:
    """Wait until UART output contains text after start_index."""
    for cycle in range(max_cycles):
        await RisingEdge(dut.i_clk)
        if text in uart_monitor.get_output()[start_index:]:
            return
    raise AssertionError(
        f"Timed out waiting for UART text '{text}' within {max_cycles} cycles"
    )


def _read_u64(signal: Any) -> int | None:
    """Read a 64-bit counter from a cocotb signal, return None if not resolvable."""
    if signal is None:
        return None
    if isinstance(signal, int):
        return signal
    try:
        value = signal.value
    except AttributeError:
        return None
    return _resolved_int(value)


def read_low_bram_words(dut: Any, byte_address: int, count: int) -> list[int]:
    """Read count 32-bit words at byte_address from the data copy of low BRAM.

    Its rows are little-endian dwords, so a word whose address has bit 2 set
    is the upper half of its row.
    """
    memory = dut.cpu_and_memory_subsystem.soc.data_memory.memory
    words = []
    for word_address in range(byte_address // 4, byte_address // 4 + count):
        row = int(memory[word_address // 2].value)
        words.append((row >> (32 * (word_address % 2))) & 0xFFFF_FFFF)
    return words


class UartMmioDebugMonitor:
    """Capture MMIO/UART RX activity for debugging uart_echo."""

    def __init__(self, dut: Any, max_events: int = 200) -> None:
        """Initialize the debug monitor with the DUT and event buffer size."""
        self.dut = dut
        self.max_events = max_events
        self.events: list[str] = []
        self._running = True
        self.cycle = 0
        self.count_mmio_status = 0
        self.count_mmio_data = 0
        self.count_uart_ready = 0
        self.count_uart_valid_rise = 0

        # Try multiple paths in case of optimizer differences
        self.mmio_read_pulse = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.soc.mmio_read_pulse",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_mmio_read_pulse",
            ],
        )
        self.mmio_load_addr = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.soc.mmio_load_addr",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_mmio_load_addr",
            ],
        )
        self.mmio_load_valid = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.soc.mmio_load_valid",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_mmio_load_valid",
            ],
        )
        self.uart_rx_ready = _get_signal(
            dut, "cpu_and_memory_subsystem.o_uart_rx_ready"
        )
        self.uart_rx_valid = _get_signal(
            dut, "cpu_and_memory_subsystem.i_uart_rx_valid"
        )
        self.uart_rx_data = _get_signal(dut, "cpu_and_memory_subsystem.i_uart_rx_data")
        # Top-level UART RX CDC signals (inside frost)
        self.uart_rx_ready_top = _get_signal(dut, "uart_rx_data_ready_from_cpu")
        self.uart_rx_valid_top = _get_signal(dut, "uart_rx_data_valid_to_cpu")
        self.uart_rx_data_top = _get_signal(dut, "uart_rx_data_to_cpu")
        # uart_rx module signals (before CDC FIFO)
        self.uart_rx_module_valid = _get_signal(dut, "uart_receiver.o_valid")
        self.uart_rx_module_data = _get_signal(dut, "uart_receiver.o_data")
        self.uart_rx_module_ready = _get_signal(dut, "uart_receiver.i_ready")
        self.mmio_read_data_reg = _get_signal(
            dut, "cpu_and_memory_subsystem.soc.mmio_read_data_reg"
        )
        self.mmio_read_data_comb = _get_signal(
            dut, "cpu_and_memory_subsystem.soc.mmio_read_data_comb"
        )
        self.data_mem_or_periph = _get_signal(
            dut, "cpu_and_memory_subsystem.soc.local_resp_data"
        )
        # dc_fifo pointers and state
        self.fifo_read_ptr = _get_signal(
            dut, "uart_receive_clock_domain_crossing_fifo.read_pointer_in_output_domain"
        )
        self.fifo_write_ptr_synced = _get_signal(
            dut,
            "uart_receive_clock_domain_crossing_fifo.write_pointer_synchronized_stage2",
        )
        self.fifo_valid_reg = _get_signal(
            dut, "uart_receive_clock_domain_crossing_fifo.read_data_valid_registered"
        )
        self.fifo_o_data = _get_signal(
            dut, "uart_receive_clock_domain_crossing_fifo.o_data"
        )

    async def start(self) -> None:
        """Start the background monitoring coroutine."""
        cocotb.start_soon(self._run())

    def stop(self) -> None:
        """Stop the monitoring coroutine."""
        self._running = False

    def _record(self, msg: str) -> None:
        self.events.append(msg)
        if len(self.events) > self.max_events:
            self.events.pop(0)

    def reset_events(self, reset_counts: bool = False) -> None:
        """Clear captured events (and optionally counters)."""
        self.events = []
        if reset_counts:
            self.count_mmio_status = 0
            self.count_mmio_data = 0
            self.count_uart_ready = 0
            self.count_uart_valid_rise = 0

    def dump_recent(self) -> None:
        """Log the most recent captured events and summary statistics."""
        if not self.events:
            cocotb.log.info("UART/MMIO debug: no events captured")
            return
        cocotb.log.info(
            "UART/MMIO debug summary: "
            f"mmio_status={self.count_mmio_status} "
            f"mmio_data={self.count_mmio_data} "
            f"uart_ready={self.count_uart_ready} "
            f"uart_valid_rise={self.count_uart_valid_rise}"
        )
        cocotb.log.info("UART/MMIO debug (most recent events):")
        for line in self.events:
            cocotb.log.info(line)

    async def _run(self) -> None:
        prev_uart_valid = False
        while self._running:
            await RisingEdge(self.dut.i_clk)
            self.cycle += 1

            mmio_pulse = _read_bool(self.mmio_read_pulse)
            uart_valid = _read_bool(self.uart_rx_valid)
            uart_ready = _read_bool(self.uart_rx_ready)
            mmio_addr = _read_int(self.mmio_load_addr)
            mmio_valid = _read_bool(self.mmio_load_valid)
            uart_data = _read_int(self.uart_rx_data)
            uart_valid_top = _read_bool(self.uart_rx_valid_top)
            uart_ready_top = _read_bool(self.uart_rx_ready_top)
            uart_data_top = _read_int(self.uart_rx_data_top)
            mmio_data_reg = _read_int(self.mmio_read_data_reg)
            mmio_data_comb = _read_int(self.mmio_read_data_comb)
            data_mem_or_periph = _read_int(self.data_mem_or_periph)

            if mmio_pulse and mmio_addr is not None:
                if mmio_addr == UART_RX_STATUS_MMIO_ADDR:
                    self.count_mmio_status += 1
                if mmio_addr == UART_RX_DATA_MMIO_ADDR:
                    self.count_mmio_data += 1

                status_bit = (mmio_data_reg or 0) & 0x1
                should_record = False
                if mmio_addr == UART_RX_DATA_MMIO_ADDR:
                    should_record = True
                elif mmio_addr == UART_RX_STATUS_MMIO_ADDR and (
                    status_bit or uart_valid
                ):
                    should_record = True
                elif uart_ready or uart_valid:
                    should_record = True

                if should_record:
                    self._record(
                        f"cycle={self.cycle} mmio_pulse=1 addr=0x{mmio_addr:08x} "
                        f"mmio_valid={mmio_valid} uart_valid={uart_valid} "
                        f"uart_ready={uart_ready} uart_data=0x{(uart_data or 0):02x} "
                        f"uart_valid_top={uart_valid_top} uart_ready_top={uart_ready_top} "
                        f"uart_data_top=0x{(uart_data_top or 0):02x} "
                        f"mmio_data_reg=0x{(mmio_data_reg or 0):08x} "
                        f"mmio_data_comb=0x{(mmio_data_comb or 0):08x} "
                        f"mem_or_periph=0x{(data_mem_or_periph or 0):08x}"
                    )
            if uart_ready:
                self.count_uart_ready += 1
                fifo_rptr = _read_int(self.fifo_read_ptr)
                fifo_wptr_sync = _read_int(self.fifo_write_ptr_synced)
                fifo_valid = _read_bool(self.fifo_valid_reg)
                fifo_data = _read_int(self.fifo_o_data)
                self._record(
                    f"cycle={self.cycle} uart_ready=1 addr=0x{(mmio_addr or 0):08x} "
                    f"uart_valid={uart_valid} uart_data=0x{(uart_data or 0):02x} "
                    f"fifo_rptr={fifo_rptr} fifo_wptr_sync={fifo_wptr_sync} "
                    f"fifo_valid={fifo_valid} fifo_data=0x{(fifo_data or 0):02x}"
                )
            if uart_valid and not prev_uart_valid:
                self.count_uart_valid_rise += 1
                fifo_rptr = _read_int(self.fifo_read_ptr)
                fifo_wptr_sync = _read_int(self.fifo_write_ptr_synced)
                fifo_data = _read_int(self.fifo_o_data)
                self._record(
                    f"cycle={self.cycle} uart_valid_rise data=0x{(uart_data or 0):02x} "
                    f"fifo_rptr={fifo_rptr} fifo_wptr_sync={fifo_wptr_sync} "
                    f"fifo_data=0x{(fifo_data or 0):02x}"
                )

            # Monitor uart_rx module output (before CDC FIFO)
            uart_rx_mod_valid = _read_bool(self.uart_rx_module_valid)
            uart_rx_mod_data = _read_int(self.uart_rx_module_data)
            uart_rx_mod_ready = _read_bool(self.uart_rx_module_ready)
            if uart_rx_mod_valid and not getattr(
                self, "_prev_uart_rx_mod_valid", False
            ):
                self._record(
                    f"cycle={self.cycle} UART_RX_MODULE valid_rise data=0x{(uart_rx_mod_data or 0):02x} "
                    f"ready={uart_rx_mod_ready}"
                )
            self._prev_uart_rx_mod_valid = bool(uart_rx_mod_valid)

            prev_uart_valid = bool(uart_valid)


class NicEchoPeer:
    """Drive the NIC wire for nic_echo and check returned frames.

    Send continuous 10GBASE-R idles and frames on the RX MAC clock with one
    scrambler state across all program boots. Start the TX collector when the
    initial system reset is released and restart its decoder at each raw-valid
    gap.

    The plan matches sw/apps/nic_echo/main.c: intact frames must echo,
    oversize frames truncate without echo, and foreign frames are filtered.
    """

    STATION = bytes([0x02, 0x11, 0x22, 0x33, 0x44, 0x55])
    OTHER = bytes([0x02, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE])
    BROADCAST = bytes([0xFF] * 6)
    MULTICAST = bytes([0x01, 0x00, 0x5E, 0x01, 0x02, 0x03])
    PEER = bytes([0x02, 0x66, 0x77, 0x88, 0x99, 0xAA])
    IDLE = (0x0707070707070707, 0xFF)

    def __init__(self, dut: Any, uart_monitor: "UartMonitor") -> None:
        """Start sending RX idles and defer the traffic plan until the app is ready."""
        from collections import deque

        from net10g.test_codec import encode_reference
        from net10g.test_integration import WireReceiver, frame_words
        from net10g.test_scrambler import SerialReference

        self._encode = encode_reference
        self._frame_words = frame_words
        self._receiver_cls = WireReceiver
        self._scrambler_cls = SerialReference
        self.dut = dut
        self.uart = uart_monitor
        self.rng = random.Random(0x5EED)
        self.incoming: Any = deque()
        self.words: Any = deque()
        self.frames: list[bytes] = []
        self.expected: list[bytes] = []
        self._scrambler = SerialReference()
        self._reservoir = 0
        self._count = 0
        self._receiver = WireReceiver()
        self._streaming = False
        self._collector: Any = None
        self._driver: Any = None
        dut.i_nic_rx_signal_ok.value = 1
        cocotb.start_soon(self._feed())

    def _frame(self, da: bytes, length: int) -> bytes:
        body = bytes(self.rng.getrandbits(8) for _ in range(length - 12))
        return da + self.PEER + body

    def plan(self) -> list[tuple[bytes, str]]:
        """Return the frames in order with their fate: echo, trunc or filtered."""
        items: list[tuple[bytes, str]] = []
        # Singles of every class, spaced out.
        for da, n in (
            (self.STATION, 60),
            (self.STATION, 61),
            (self.BROADCAST, 100),
            (self.MULTICAST, 200),
            (self.STATION, 1518),
            (self.STATION, 20),
        ):
            items.append((self._frame(da, n), "echo"))
        items.append((self._frame(self.OTHER, 300), "filtered"))
        # A burst larger than the RX ring: frames wait in the MAC while the
        # app reposts descriptors.
        for k in range(12):
            items.append((self._frame(self.STATION, 64 + 23 * k), "echo"))
        # Jumbo frames longer than the buffers, another foreign frame, then the last ones.
        items.append((self._frame(self.STATION, 9000), "trunc"))
        items.append((self._frame(self.OTHER, 200), "filtered"))
        items.append((self._frame(self.STATION, 9000), "trunc"))
        for n in (500, 1518, 77, 1000):
            items.append((self._frame(self.STATION, n), "echo"))
        return items

    def _encode_next(self) -> None:
        data, ctrl = self.words.popleft() if self.words else self.IDLE
        payload, header, error = self._encode(list(data.to_bytes(8, "little")), ctrl)
        assert not error
        block = (self._scrambler.word(payload) << 2) | header
        self._reservoir |= block << self._count
        self._count += 66
        while self._count >= 64:
            self.incoming.append(self._reservoir & ((1 << 64) - 1))
            self._reservoir >>= 64
            self._count -= 64

    async def _feed(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_nic_rx_clk)
            if not self.incoming:
                self._encode_next()
            dut.i_nic_rx_raw_data.value = self.incoming.popleft()
            dut.i_nic_rx_raw_valid.value = 1

    async def _collect(self) -> None:
        dut = self.dut
        while True:
            await FallingEdge(dut.i_nic_tx_clk)
            if int(dut.o_nic_tx_raw_valid.value):
                if not self._streaming:
                    self._receiver = self._receiver_cls()
                    self._streaming = True
                self._receiver.word(int(dut.o_nic_tx_raw_data.value))
                if self._receiver.frames:
                    self.frames += self._receiver.frames
                    self._receiver.frames = []
            else:
                self._streaming = False

    def start_collect(self) -> None:
        """Start checking raw TX once the first cold reset has reached the MAC."""
        if self._collector is None:
            self._collector = cocotb.start_soon(self._collect())

    def start_run(self) -> None:
        """Arm the plan for one program run (the app announces readiness)."""
        self.frames = []
        self.expected = []
        if self._driver is not None:
            self._driver.cancel()
        self._driver = cocotb.start_soon(self._drive())

    async def _drive(self) -> None:
        dut = self.dut
        while not self.uart.contains("echo ready"):
            for _ in range(200):
                await RisingEdge(dut.i_clk)
        items = self.plan()
        self.expected = [f.ljust(60, b"\0") for f, fate in items if fate == "echo"]
        burst = False
        for f, fate in items:
            self.words.extend(self._frame_words(f))
            burst = 64 <= len(f) < 400 and fate == "echo"
            if not burst:
                # Space the singles: let the app take each one before the next.
                for _ in range(300):
                    await RisingEdge(dut.i_clk)

    def verify(self) -> None:
        """Every frame the app should have echoed came back, in order and intact."""
        assert self.frames == self.expected, (
            f"echoed {len(self.frames)} frames, expected {len(self.expected)}"
            + ("" if len(self.frames) != len(self.expected) else ": contents differ")
        )


class EccReportDriver:
    """Play the X3's ECC reader for the memory error tests and ddr_walk.

    Hold i_ecc_present high. For memerr_test, each time the program enables
    both ECC kinds in the memory error unit's IRQ_EN, report what
    sw/apps/memerr_test/main.c expects as the reader's one-cycle pulses: 3
    corrected errors with an address, an uncorrectable error, four polls,
    then 2 more corrected errors. For memerr_readback and ddr_walk, only poll every
    POLL_GAP cycles, as a reader of a controller without errors does.
    Error reports start after the bench completes its first reset, when
    IRQ_EN reflects software writes rather than arbitrary power-up bits.
    """

    POLL_GAP = 2000

    CE_ADDR = 0x8000_1240
    UE_ADDR = 0x8765_4300
    PULSES = (
        "i_ecc_poll",
        "i_ecc_ce_valid",
        "i_ecc_ce_addr_valid",
        "i_ecc_ue_valid",
        "i_ecc_ue_addr_valid",
    )

    def __init__(self, dut: Any) -> None:  # noqa: D107 - the class docstring covers it
        self._dut = dut
        self._irq_en = dut.cpu_and_memory_subsystem.soc.memory_errors.irq_en_q
        dut.i_ecc_present.value = 1
        for name in self.PULSES:
            getattr(dut, name).value = 0
        dut.i_ecc_ce_count.value = 0
        dut.i_ecc_ce_addr.value = 0
        dut.i_ecc_ue_addr.value = 0

    async def _pulse(self, gap: int, **values: int) -> None:
        dut = self._dut
        for _ in range(gap):
            await FallingEdge(dut.i_clk)
        for name, value in values.items():
            getattr(dut, name).value = value
        await FallingEdge(dut.i_clk)
        for name in values:
            if name in self.PULSES:
                getattr(dut, name).value = 0

    def _ecc_enabled(self) -> bool:
        return (int(self._irq_en.value) & 0x3) == 0x3

    async def poll(self) -> None:
        """Pulse i_ecc_poll forever."""
        while True:
            await self._pulse(self.POLL_GAP, i_ecc_poll=1)

    async def run(self) -> None:
        """Report once per enabling of IRQ_EN's ECC bits, across runs."""
        dut = self._dut
        while True:
            while not self._ecc_enabled():
                await RisingEdge(dut.i_clk)
            await self._pulse(
                200,
                i_ecc_ce_valid=1,
                i_ecc_ce_count=3,
                i_ecc_ce_addr_valid=1,
                i_ecc_ce_addr=self.CE_ADDR,
            )
            await self._pulse(
                50, i_ecc_ue_valid=1, i_ecc_ue_addr_valid=1, i_ecc_ue_addr=self.UE_ADDR
            )
            for _ in range(4):
                await self._pulse(10, i_ecc_poll=1)
            await self._pulse(50, i_ecc_ce_valid=1, i_ecc_ce_count=2)
            # The program, or the reset before the next run, disables them.
            while self._ecc_enabled():
                await RisingEdge(dut.i_clk)


def uart_success_texts() -> tuple[str, ...]:
    """Return the texts a boot lane requires on the console, in order.

    FROST_UART_SUCCESS_MARKER replaces the program's own pass marker for a lane
    whose program prints none (the boot ROM and the FSBL): texts separated by
    "|", every one required, each after the one before it. Unset for every
    other lane.
    """
    marker = os.environ.get("FROST_UART_SUCCESS_MARKER", "")
    return tuple(text for text in marker.split("|") if text)


def uart_failure_texts() -> tuple[str, ...]:
    """Return FROST_UART_FAIL_TEXT's texts ("|" between them); any one fails the run."""
    texts = os.environ.get("FROST_UART_FAIL_TEXT", "")
    return tuple(text for text in texts.split("|") if text)


def expected_console() -> list[str] | None:
    """Return the lines of FROST_EXPECTED_CONSOLE, or None when it is unset.

    Default builds compare each boot's UART output from its banner through the
    verdict drain and check it again after the remaining monitors finish.
    Builds with nonempty custom firmware flags use the program's verdict.
    """
    name = os.environ.get("FROST_EXPECTED_CONSOLE", "")
    if not name:
        return None
    path = Path(name)
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[2] / path
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[-1] not in (PASS_MARKER, FAIL_MARKER):
        raise ValueError(f"{path}: an expected console ends in a verdict marker")
    return lines


def console_differences(output: str, expected: list[str]) -> list[str]:
    """Return a unified diff of a run's console against the expected lines.

    The run is the output from the first line equal to the expected first
    line; empty when the two are equal.
    """
    lines = (
        output.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n").split("\n")
    )
    start = lines.index(expected[0]) if expected[0] in lines else len(lines)
    return list(
        difflib.unified_diff(expected, lines[start:], "expected", "run", lineterm="")
    )


def success_marker_seen(output: str, success_marker: str) -> bool:
    """Return whether the console output satisfies the lane's pass condition."""
    texts = uart_success_texts()
    if not texts:
        return success_marker in output
    position = 0
    for text in texts:
        found = output.find(text, position)
        if found < 0:
            return False
        position = found + len(text)
    return True


def get_expected_behavior() -> tuple[str | None, str | None, bool, str | None]:
    """Return (success_marker, initial_text, has_defined_endpoint, app_name).

    Open-ended tests use initial_text. The fatal-stop tests use app_name
    to select the required hardware observations. It also selects the timeout.
    """
    # The sw.mem symlink identifies the program under test. It lives in the
    # current working directory (tests/), not next to this file.
    sw_mem_path = "sw.mem"

    if os.path.islink(sw_mem_path):
        target = os.readlink(sw_mem_path)
        # Extract app name from path like "../sw/apps/hello_world/sw.mem"
        parts = target.split("/")
        if "apps" in parts:
            app_idx = parts.index("apps")
            if app_idx + 1 < len(parts):
                app_name = parts[app_idx + 1]

                if (
                    app_name == "rva23_priv_test"
                    and os.environ.get("FROST_RVA23_COUNTER_TRAPS") == "1"
                ):
                    return (COUNTER_TRAPS_MARKER, None, True, app_name)
                if app_name == "hello_world":
                    return (None, "Hello, world!", False, app_name)
                if app_name in FATAL_WRITEBACK_LINES:
                    return (None, None, True, app_name)
                if app_name == "uart_echo":
                    # Interactive test handled separately (UART input injection)
                    return (None, None, False, app_name)
                else:
                    # CoreMark also checks the complete line after the marker.
                    return (PASS_MARKER, None, True, app_name)

    return (PASS_MARKER, None, True, None)


def check_hello_world_period(output: str, period: int, greeting_cycles: int) -> None:
    """Check the timer report against the build period and the observed spacing."""
    text = output.encode("latin-1").decode("utf-8", errors="replace")
    match = re.fullmatch(
        re.escape(HELLO_WORLD_FIRST_GREETING)
        + r"Δticks = ([0-9]+) \(expect ≈ ([0-9]+)\)\r\n"
        + re.escape(HELLO_WORLD_SECOND_GREETING),
        text,
    )
    assert match is not None, f"Unexpected periodic Hello World output {text!r}"
    delta, reported_period = map(int, match.groups())
    assert reported_period == period, (
        f"Hello World reported period {reported_period}, expected {period}"
    )
    # The reported delta includes printing the first greeting. The interval
    # between writes of the two greetings includes formatting and writing the
    # report and the second greeting, with potentially cold DDR fetches.
    report_overhead = 4096
    spacing_overhead = 8192
    assert period <= delta <= period + report_overhead, (
        f"Hello World measured {delta} ticks, expected {period} to {period + report_overhead}"
    )
    assert abs(greeting_cycles - period) <= spacing_overhead, (
        f"Hello World greetings were {greeting_cycles} cycles apart, expected "
        f"{period} ± {spacing_overhead}"
    )
    cocotb.log.info(
        f"Hello World reported {delta} ticks and greetings were {greeting_cycles} cycles apart"
    )


def check_call_stress_printf(output: str) -> None:
    """Require the complete call stress transcript through the pass marker."""
    expected = (
        "Call stress test starting...\r\n"
        "Test 1: 10 simple calls...OK\r\n"
        "Test 2: 10 nested calls...OK\r\n"
        "Test 3: 10 multi-nested calls...OK\r\n"
        "Test 4: printf calls...\r\n"
        "  iteration 0\r\n  iteration 1\r\n  iteration 2\r\n  iteration 3\r\n  iteration 4\r\n"
        "Test 5: format specifiers...\r\n"
        "  int: 12345\r\n  hex: 0xdeadbeef\r\n  str: hello\r\n\r\n"
        "Total calls: 70\r\n\r\n*** ALL TESTS PASSED ***\r\n"
    )
    assert output.partition(PASS_MARKER)[0] == expected, (
        "Call stress printf transcript differs from the expected lines"
    )


def check_opensbi_dbcn(output: str) -> None:
    """Compare the entire DBCN write between the section header and its count check."""
    _, header, remainder = output.partition("\nE: console\r\n")
    message, count_check, _ = remainder.partition(
        "  ok   DBCN write returned the byte count\r\n"
    )
    # OpenSBI adds a CR before the payload's LF on this console device.
    expected = "  [DBCN] hello from the SBI console\r\r\n"
    assert header and count_check and message == expected, (
        f"OpenSBI DBCN output was {message!r}, expected {expected!r} followed by the count check"
    )


def _check_mispen(output: str) -> None:
    """Validate the full measurement table and the conditional penalty divisor."""
    names = "COND JR CALL RET CONDL JRL CALLL RETL BTB BTBL".split()
    expected = [(name, phase) for name in names for phase in "WPR"]
    rows = re.findall(
        r"^MISPEN (\w+) ([WPR]) mispredicts=(\d+) cycles=(\d+) instret=(\d+)\r?$",
        output,
        re.MULTILINE,
    )
    assert [(name, phase) for name, phase, *_ in rows] == expected, rows
    for name, phase, _, cycles, retired in rows:
        assert int(cycles) > 0 and int(retired) > 0, (name, phase, cycles, retired)
    predictable, varying = int(rows[1][2]), int(rows[2][2])
    assert varying > predictable, (
        f"Invalid COND miss contrast: P={predictable} R={varying}"
    )


def _native_cycle() -> int:
    """Return the edge number in the synchronous Run 1 measurement.

    The first rise is at 1 ps. The program loop observes each CPU write
    on the next edge, at the completed cycle count used by the native bench.
    """
    cycle, phase = divmod(int(get_sim_time("ps")) - 1, CLK_PERIOD_NS * 1000)
    if phase or os.environ.get("FROST_CPU_PERIOD_PS"):
        raise AssertionError("native parity requires synchronous system clock edges")
    return cycle


def _write_native_capture(
    directory: Path,
    app: str | None,
    uart: bytes,
    *,
    reset_cycles: int,
    program_cycles: int,
    marker_cycle: int,
    image_sha256: str,
) -> None:
    """Publish one successful Run 1 before the separate serial pin check."""
    from cocotb_tests.sim_assertions import simulation_assertions_enabled

    cycles = _native_cycle()
    check_cycles = 0
    drain_cycles = 0
    if app == "coremark":
        check_cycles = cycles - marker_cycle
        cycles = marker_cycle
    elif app != "hello_world" or uart != HELLO_LINE:
        raise AssertionError("native parity requires CoreMark or the first hello line")
    else:
        drain_cycles = cycles - marker_cycle
    with (directory / CAPTURE_UART).open("xb") as stream:
        stream.write(uart)
    with (directory / CAPTURE_SUMMARY).open("x") as stream:
        json.dump(
            dict(
                app=app,
                mem_config=os.environ.get("FROST_COCOTB_MEM_CONFIG", "bram"),
                image_sha256=image_sha256,
                reset_cycles=reset_cycles,
                program_cycles=program_cycles,
                marker_cycle=marker_cycle,
                drain_cycles=drain_cycles,
                cycles=cycles,
                verdict_check_cycles=check_cycles,
                uart_bytes=len(uart),
                assertions_armed=simulation_assertions_enabled(),
                stop_reason="marker",
                passed=True,
                failed=False,
            ),
            stream,
        )


async def run_until_complete(
    dut: Any,
    uart_monitor: UartMonitor,
    success_marker: str | None,
    initial_text: str | None,
    has_defined_endpoint: bool,
    max_cycles: int,
    run_number: int,
    app_name: str | None = None,
    on_timeout: Callable[[int, int], None] | None = None,
) -> None:
    """Observe the program endpoint and reject failures through the UART drain.

    uart_monitor must already be running. Open-ended tests use initial_text
    instead of success_marker. max_cycles bounds the wait for a marker.
    The drain and final verdict checks follow that edge. run_number is a
    1-based log index, and app_name selects tracing and diagnostics.
    On timeout, call on_timeout with the run number and cycle budget before
    raising the UART timeout. Raise AssertionError on failure or timeout.
    """
    test_passed = False
    failure_reason: str | None = None
    expected_lines = expected_console()
    console_diff: list[str] = []
    cycle = 0
    hello_world_period = (
        int(os.environ["FROST_HELLO_WORLD_PERIOD_TICKS"])
        if app_name == "hello_world" and initial_text == HELLO_WORLD_SECOND_GREETING
        else None
    )
    first_greeting_cycle = None
    retired_count = 0
    last_progress_retired = 0
    is_coremark_like = app_name is not None and app_name.startswith("coremark")
    fefuzz_activity = FefuzzActivity(dut) if app_name == "fefuzz" else None
    walk_watch = (
        MMU_WATCHES[app_name](dut) if app_name and app_name in MMU_WATCHES else None
    )
    mret_watch = None
    if app_name is not None and app_name in MRET_PROGRAMS:
        from cocotb_tests.mret_watch import MretWatch

        mret_watch = MretWatch(dut, app_name)
    capture = os.environ.get("FROST_NATIVE_CAPTURE") if run_number == 1 else None
    reset_cycles = _native_cycle() + 1 if capture else 0
    image_sha256 = image_hash(Path.cwd()) if capture else ""
    capture_marker = (success_marker or initial_text) if capture else None
    marker_cycle: int | None = None
    progress_interval = 0
    if os.environ.get("COCOTB_PROGRESS_INTERVAL") is not None:
        progress_interval = int(os.environ["COCOTB_PROGRESS_INTERVAL"])
    elif is_coremark_like:
        progress_interval = int(
            os.environ.get("COCOTB_COREMARK_PROGRESS_INTERVAL", 500_000)
        )
    # FROST_IRQ_PRECISION_CHECK logs each interrupt take (up to
    # FROST_IRQ_PRECISION_EVENT_LIMIT) and fails a run that takes none.
    # FROST_IRQ_PRECISION_STRICT also fails a take in whose cycle the
    # registered commit bus writes x1 or x2 at the saved PC, and a take inside
    # FROST_IRQ_CALLEE_SYMBOL (default irq_stack_slot_callee), past its first
    # instruction, while x2 was last written outside that function.
    irq_precision_check = os.environ.get("FROST_IRQ_PRECISION_CHECK") == "1"
    irq_precision_strict = os.environ.get("FROST_IRQ_PRECISION_STRICT") == "1"
    irq_low_ra_assert = os.environ.get("FROST_IRQ_LOW_RA_ASSERT") == "1"
    irq_precision_event_limit = int(
        os.environ.get("FROST_IRQ_PRECISION_EVENT_LIMIT", "64")
    )
    irq_precision_events: list[str] = []
    irq_take_count = 0
    external_irq_symbol = os.environ.get("FROST_EXTERNAL_IRQ_SYMBOL")
    external_irq_enabled = bool(external_irq_symbol)
    external_irq_offset = int(os.environ.get("FROST_EXTERNAL_IRQ_OFFSET", "0"), 0)
    external_irq_max_pulses = int(os.environ.get("FROST_EXTERNAL_IRQ_MAX_PULSES", "1"))
    external_irq_hold_cycles = int(
        os.environ.get("FROST_EXTERNAL_IRQ_HOLD_CYCLES", "1")
    )
    retire_sig = None
    # Slot 2 of the combinational commit bus, read wherever retire_sig is.
    retire_2_sig = None
    retire_2_pc_sig = None
    pc_sig = None
    pc_vld_sig = None
    mem_rd_en_sig = None
    mem_addr_sig = None
    mem_wr_en_sig = None
    sq_count_sig = None
    sq_full_sig = None
    rob_count_sig = None
    dispatch_stall_sig = None
    retire_pc_sig = None
    retire_mispredict_sig = None
    branch_pred_off_sig = None
    if_btb_pred_sig = None
    pd_btb_pred_sig = None
    id_btb_pred_sig = None
    lq_issue_mem_found_sig = None
    lq_sq_check_valid_sig = None
    lq_sq_can_issue_sig = None
    lq_sq_do_forward_sig = None
    lq_cache_hit_fast_path_sig = None
    lq_mem_outstanding_sig = None
    btb_hit_sig = None
    btb_pred_taken_sig = None
    pred_used_sig = None
    pred_holdoff_sig = None
    if_pc_sig = None
    if_sel_nop_sig = None
    if_sel_compressed_sig = None
    if_raw_parcel_sig = None
    if_effective_instr_sig = None
    pd_pc_sig = None
    pd_instr_sig = None
    id_pc_sig = None
    id_instr_sig = None
    id_op_sig = None
    int_rf_write_ports: list[tuple[Any, Any, Any, Any]] = []
    issue_valid_sig = None
    issue_pc_sig = None
    issue_pred_taken_sig = None
    control_flow_trace_label = None
    control_flow_trace_ranges: list[tuple[int, int]] | None = None
    control_flow_trace_env = os.environ.get("FROST_CONTROL_FLOW_TRACE_RANGES")
    branch_taken_live_sig = None
    branch_target_live_sig = None
    btb_update_sig = None
    btb_update_pc_sig = None
    btb_update_target_sig = None
    btb_update_taken_sig = None
    btb_update_compressed_sig = None
    if_control_flow_holdoff_sig = None
    if_stall_sig = None
    if_stall_registered_sig = None
    front_end_cf_serialize_stall_sig = None
    front_end_stall_q_sig = None
    replay_after_dispatch_stall_q_sig = None
    replay_after_serialize_stall_q_sig = None
    if_ras_ckpt_tos_sig = None
    if_ras_ckpt_vc_sig = None
    pd_ras_ckpt_tos_sig = None
    pd_ras_ckpt_vc_sig = None
    id_ras_ckpt_tos_sig = None
    id_ras_ckpt_vc_sig = None
    ras_misprediction_live_sig = None
    ras_restore_tos_live_sig = None
    ras_restore_valid_count_live_sig = None
    ras_pop_after_restore_live_sig = None
    commit_valid_live_sig = None
    commit_pc_live_sig = None
    commit0_dest_valid_sig = None
    commit0_dest_rf_sig = None
    commit0_dest_reg_sig = None
    commit0_value_sig = None
    commit1_valid_sig = None
    commit1_pc_sig = None
    commit1_dest_valid_sig = None
    commit1_dest_rf_sig = None
    commit1_dest_reg_sig = None
    commit1_value_sig = None
    commit_is_return_live_sig = None
    commit_is_call_live_sig = None
    commit_checkpoint_id_live_sig = None
    commit_has_checkpoint_live_sig = None
    commit_predicted_taken_live_sig = None
    commit_branch_taken_live_sig = None
    checkpoint_save_sig = None
    checkpoint_id_sig = None
    checkpoint_restore_sig = None
    checkpoint_restore_id_sig = None
    checkpoint_free_sig = None
    checkpoint_free_id_sig = None
    checkpoint_in_use_sig = None
    checkpoint_available_sig = None
    checkpoint_alloc_id_sig = None
    checkpoint_flush_pending_sig = None
    early_mispredict_pending_sig = None
    mispredict_recovery_pending_sig = None
    correct_branch_commit_pending_sig = None
    flush_en_live_sig = None
    flush_tag_live_sig = None
    if_valid_live_sig = None
    pd_valid_live_sig = None
    id_valid_live_sig = None
    post_flush_holdoff_live_sig = None
    csr_in_flight_live_sig = None
    pipeline_stall_live_sig = None
    pipeline_stall_registered_live_sig = None
    rob_full_live_sig = None
    int_rs_full_live_sig = None
    mul_rs_full_live_sig = None
    mem_rs_full_live_sig = None
    fp_rs_full_live_sig = None
    lq_full_live_sig = None
    sq_full_live_sig = None
    head_tag_live_sig = None
    head_valid_live_sig = None
    head_done_live_sig = None
    head_pc_live_sig = None
    head_is_branch_live_sig = None
    head_is_store_live_sig = None
    head_has_checkpoint_live_sig = None
    checkpoint_available_live_sig = None
    issue_valid_live_sig = None
    issue_pc_live_sig = None
    rs_dispatch_valid_live_sig = None
    rs_dispatch_pc_live_sig = None
    rs_dispatch_rob_tag_live_sig = None
    rs_dispatch_src1_ready_live_sig = None
    rs_dispatch_src1_tag_live_sig = None
    rs_dispatch_src2_ready_live_sig = None
    rs_dispatch_src2_tag_live_sig = None
    rat_a0_valid_sig = None
    rat_a0_tag_sig = None
    rat_a0_commit_hit_sig = None
    rat_a0_commit_tag_match_sig = None
    rat_a0_alloc_hit_sig = None
    rat_alloc_valid_sig = None
    rat_alloc_dest_rf_sig = None
    rat_alloc_dest_reg_sig = None
    rat_alloc_rob_tag_sig = None
    last_a0_alloc_pc_sig = None
    last_a0_alloc_tag_sig = None
    rob_alloc_valid_live_sig = None
    rob_alloc_pc_live_sig = None
    rob_alloc_is_csr_live_sig = None
    rob_alloc_is_mret_live_sig = None
    id_instruction_live_sig = None
    trap_taken_live_sig = None
    trap_taken_reg_dbg_sig = None
    trap_cause_internal_live_sig = None
    mret_taken_live_sig = None
    trap_target_live_sig = None
    trap_pending_live_sig = None
    rob_trap_pc_live_sig = None
    trap_pc_internal_live_sig = None
    interrupt_resume_pc_live_sig = None
    csr_commit_fire_live_sig = None
    csr_mepc_live_sig = None
    flush_all_live_sig = None
    port0_int_we_sig = None
    port0_int_addr_sig = None
    port0_int_data_sig = None
    port1_int_we_sig = None
    port1_int_addr_sig = None
    port1_int_data_sig = None
    rob_commit0_reg_valid_sig = None
    rob_commit0_reg_pc_sig = None
    rob_commit0_reg_dest_valid_sig = None
    rob_commit0_reg_dest_rf_sig = None
    rob_commit0_reg_dest_reg_sig = None
    rob_commit1_reg_valid_sig = None
    rob_commit1_reg_pc_sig = None
    rob_commit1_reg_dest_valid_sig = None
    rob_commit1_reg_dest_rf_sig = None
    rob_commit1_reg_dest_reg_sig = None
    coremark_cf_debug_enabled = (
        is_coremark_like and os.environ.get("FROST_COREMARK_CF_DEBUG") == "1"
    )
    coremark_if_check_enabled = (
        is_coremark_like and os.environ.get("FROST_COREMARK_IF_CHECK") == "1"
    )
    coremark_matrix_expected: dict[int, tuple[int, int]] = {}
    coremark_symbol_ranges: dict[str, tuple[int, int]] = {}
    # Both diagnostics follow one function in sw.S. The default build
    # keeps the matrix kernel and inlines calc_func. For other builds
    # select a symbol that survived inlining. A missing name fails the
    # requested check. Only the optional range list skips absent names.
    coremark_if_check_symbol = os.environ.get(
        "FROST_COREMARK_IF_CHECK_SYMBOL", "core_bench_matrix"
    )
    coremark_if_check_count = 0
    coremark_if_check_alloc_sig = None
    coremark_if_check_slot2: _PackedStruct | None = None
    coremark_if_check_rvc_expand: Callable[[int], tuple[int, bool]] | None = None
    coremark_if_check_compressed = 0
    coremark_retire_trace_path = (
        os.environ.get("FROST_COREMARK_RETIRE_TRACE_PATH") if is_coremark_like else None
    )
    coremark_retire_trace_symbol = os.environ.get(
        "FROST_COREMARK_RETIRE_TRACE_SYMBOL", "core_bench_matrix"
    )
    coremark_matrix_base_pc: int | None = None
    coremark_matrix_last_pc: int | None = None
    coremark_retire_trace_file: TextIO | None = None
    coremark_retire_trace_count = 0
    coremark_retire_trace_limit = 20000
    coremark_retire_commits: tuple[_PackedStruct, _PackedStruct] | None = None
    coremark_retire_slot2_valid_sig = None
    coremark_retire_slot2_pc_sig = None
    # The performance model's calibration trace (calibration_trace.py), None
    # unless FROST_CALIBRATION_TRACE_PATH asks for this run.
    capture_service = (
        CaptureServiceMonitor(dut, app_name, _load_symbol_machine_code)
        if os.environ.get("FROST_CAPTURE_SERVICE_CHECK") == "1"
        else None
    )
    calibration = CalibrationTrace.from_environment(
        dut,
        app_name=app_name,
        run_number=run_number,
        num_runs=NUM_RUNS,
        clock_period_ns=int(
            os.environ.get("FROST_CPU_PERIOD_PS", str(CLK_PERIOD_NS * 1000))
        )
        / 1000,
        symbol_code=_load_symbol_machine_code,
    )
    if control_flow_trace_env:
        parsed_ranges: list[tuple[int, int]] = []
        for raw_range in control_flow_trace_env.split(","):
            raw_range = raw_range.strip()
            if not raw_range:
                continue
            if "-" not in raw_range:
                raise ValueError(
                    "FROST_CONTROL_FLOW_TRACE_RANGES entries must be start-end"
                )
            start_text, end_text = raw_range.split("-", 1)
            parsed_ranges.append((int(start_text, 0), int(end_text, 0)))
        control_flow_trace_ranges = parsed_ranges
        control_flow_trace_label = os.environ.get(
            "FROST_CONTROL_FLOW_TRACE_LABEL", f"{app_name or 'program'} trace"
        )
    if (
        progress_interval
        or irq_precision_check
        or external_irq_enabled
        or coremark_if_check_enabled
        or coremark_retire_trace_path is not None
    ):
        retire_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_valid"
        )
        retire_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_pc"
        )
        retire_2_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_valid"
        )
        retire_2_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_pc"
        )
        retire_mispredict_sig = _get_signal(dut, COMMIT_MISPREDICTION_PATH)
        pc_sig = _get_signal(dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_pc")
        pc_vld_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_pc_vld"
        )
        mem_rd_en_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_data_mem_read_enable"
        )
        mem_addr_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_data_mem_addr"
        )
        mem_wr_en_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_data_mem_per_byte_wr_en"
        )
        sq_count_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.sq_count"
        )
        sq_full_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.sq_full"
        )
        rob_count_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_count"
        )
        dispatch_stall_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_dispatch_stall"
        )
        head_tag_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.head_tag"
        )
        head_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.head_valid"
        )
        head_done_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.head_done"
        )
        head_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rob.head_pc"
        )
        head_is_branch_live_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rob.head_is_branch",
        )
        head_is_store_live_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rob.head_is_store",
        )
        head_has_checkpoint_live_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rob.head_has_checkpoint",
        )
        checkpoint_available_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_available"
        )
        issue_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_valid"
        )
        issue_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_pc"
        )
        rs_dispatch_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_valid"
        )
        rs_dispatch_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_pc"
        )
        rs_dispatch_rob_tag_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_rob_tag"
        )
        rs_dispatch_src1_ready_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_src1_ready"
        )
        rs_dispatch_src1_tag_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_src1_tag"
        )
        rs_dispatch_src2_ready_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_src2_ready"
        )
        rs_dispatch_src2_tag_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rs_dispatch_src2_tag"
        )
        rat_a0_valid_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rat.dbg_int_a0_valid",
        )
        rat_a0_tag_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rat.dbg_int_a0_tag",
        )
        rat_a0_commit_hit_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rat.dbg_int_a0_commit_hit",
        )
        rat_a0_commit_tag_match_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rat.dbg_int_a0_commit_tag_match",
        )
        rat_a0_alloc_hit_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_rat.dbg_int_a0_alloc_hit",
        )
        rat_alloc_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rat_alloc_valid"
        )
        rat_alloc_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rat_alloc_dest_rf"
        )
        rat_alloc_dest_reg_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rat_alloc_dest_reg"
        )
        rat_alloc_rob_tag_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rat_alloc_rob_tag"
        )
        last_a0_alloc_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_last_a0_alloc_pc"
        )
        last_a0_alloc_tag_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_last_a0_alloc_tag"
        )
        branch_pred_off_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.disable_branch_prediction_ooo",
        )
        if_stall_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pipeline_stall"
        )
        if_stall_registered_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pipeline_stall_registered",
        )
        front_end_cf_serialize_stall_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_front_end_cf_serialize_stall",
        )
        front_end_stall_q_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_stall_q"
        )
        replay_after_dispatch_stall_q_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_replay_after_dispatch_stall_q",
        )
        if coremark_cf_debug_enabled:
            if_btb_pred_sig = _struct_field(
                dut,
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
                IF_TO_PD_FIELDS,
                "btb_predicted_taken",
            )
            pd_btb_pred_sig = _struct_field(
                dut,
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_pd_to_id",
                PD_TO_ID_FIELDS,
                "btb_predicted_taken",
            )
            id_btb_pred_sig = _struct_field(
                dut,
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_id_to_ex",
                ID_TO_EX_FIELDS,
                "btb_predicted_taken",
            )
        lq_issue_mem_found_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_lq.issue_mem_found",
        )
        lq_sq_check_valid_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.sq_check_valid",
        )
        lq_sq_can_issue_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_lq.sq_can_issue",
        )
        lq_sq_do_forward_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_lq.sq_do_forward",
        )
        lq_cache_hit_fast_path_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_lq.cache_hit_fast_path",
        )
        lq_mem_outstanding_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.u_tomasulo.u_lq.mem_outstanding",
        )
        if_pc_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "program_counter",
        )
        if_sel_nop_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "sel_nop",
        )
        if_sel_compressed_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "sel_compressed",
        )
        if_raw_parcel_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "raw_parcel",
        )
        if_effective_instr_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "effective_instr",
        )
        pd_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_pc"
        )
        pd_instr_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_instr"
        )
        id_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_pc"
        )
        id_instr_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_instr"
        )
        id_op_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_id_to_ex",
            ID_TO_EX_FIELDS,
            "instruction_operation",
        )
        issue_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_valid"
        )
        issue_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_pc"
        )
        if coremark_if_check_enabled:
            coremark_matrix_expected = _load_symbol_machine_code(
                coremark_if_check_symbol, app_name
            )
            if not coremark_matrix_expected:
                raise AssertionError(
                    f"FROST_COREMARK_IF_CHECK_SYMBOL={coremark_if_check_symbol!r} "
                    "has no code in sw.S; name a function this build contains"
                )
            coremark_if_check_alloc_sig = _get_signal(
                dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_alloc_valid"
            )
            _require_signals(
                "FROST_COREMARK_IF_CHECK",
                {
                    "cpu_inst.dbg_rob_alloc_valid": coremark_if_check_alloc_sig,
                    "cpu_inst.dbg_id_pc": id_pc_sig,
                    "cpu_inst.dbg_id_instr": id_instr_sig,
                },
            )
            coremark_if_check_slot2 = _packed_struct(
                dut,
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_id_to_ex_2",
                ID_TO_EX_FIELDS,
                "FROST_COREMARK_IF_CHECK",
            )
            coremark_if_check_rvc_expand = _load_rvc_expand()
        coremark_symbol_ranges = _load_symbol_ranges(
            [
                "core_bench_list",
                "calc_func",
                "matrix_test",
                "core_bench_matrix",
                "core_state_transition",
                "core_bench_state",
                "crc16",
                "crcu16",
            ],
            app_name,
        )
        if coremark_retire_trace_path is not None:
            retire_trace_range = _load_symbol_ranges(
                [coremark_retire_trace_symbol], app_name
            ).get(coremark_retire_trace_symbol)
            if retire_trace_range is None:
                raise AssertionError(
                    "FROST_COREMARK_RETIRE_TRACE_SYMBOL="
                    f"{coremark_retire_trace_symbol!r} is not in sw.S; name a "
                    "function this build contains"
                )
            coremark_matrix_base_pc = retire_trace_range[0]
            coremark_matrix_last_pc = retire_trace_range[1] - 1
            coremark_retire_slot2_valid_sig = _get_signal(
                dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_valid"
            )
            coremark_retire_slot2_pc_sig = _get_signal(
                dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_pc"
            )
            _require_signals(
                "FROST_COREMARK_RETIRE_TRACE_PATH",
                {
                    "cpu_inst.dbg_commit_valid": retire_sig,
                    "cpu_inst.dbg_commit_pc": retire_pc_sig,
                    "cpu_inst.dbg_commit_2_valid": coremark_retire_slot2_valid_sig,
                    "cpu_inst.dbg_commit_2_pc": coremark_retire_slot2_pc_sig,
                },
            )
            coremark_retire_commits = (
                _packed_struct(
                    dut,
                    "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_commit_comb",
                    COMMIT_FIELDS,
                    "FROST_COREMARK_RETIRE_TRACE_PATH",
                ),
                _packed_struct(
                    dut,
                    "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_commit_comb_2",
                    COMMIT_FIELDS,
                    "FROST_COREMARK_RETIRE_TRACE_PATH",
                ),
            )
            # Every run appends its samples under a "# run N" line; the first
            # run starts a new file. Line buffering keeps the samples a
            # failing run wrote.
            coremark_retire_trace_file = Path(coremark_retire_trace_path).open(
                "w" if run_number == 1 else "a", buffering=1
            )
            coremark_retire_trace_file.write(f"# run {run_number}\n")
    if (
        app_name in {"branch_pred_test", "ras_stress_test"}
        or control_flow_trace_ranges
        or os.environ.get("FROST_CHECKPOINT_TRACE") == "1"
    ):
        retire_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_valid"
        )
        retire_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_pc"
        )
        retire_2_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_valid"
        )
        retire_2_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_pc"
        )
        retire_mispredict_sig = _get_signal(dut, COMMIT_MISPREDICTION_PATH)
        pc_sig = _get_signal(dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_pc")
        pc_vld_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.o_pc_vld"
        )
        branch_pred_off_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.disable_branch_prediction_ooo",
        )
        dispatch_stall_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_dispatch_stall"
        )
        if_stall_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pipeline_stall"
        )
        if_stall_registered_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pipeline_stall_registered",
        )
        front_end_cf_serialize_stall_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_front_end_cf_serialize_stall",
        )
        front_end_stall_q_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_stall_q"
        )
        replay_after_dispatch_stall_q_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_replay_after_dispatch_stall_q",
        )
        replay_after_serialize_stall_q_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_replay_after_serialize_stall_q",
        )
        btb_hit_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.btb_taken_raw",
        )
        btb_pred_taken_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f0_btb_valid",
        )
        pred_used_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f0_btb_steer_now",
        )
        pred_holdoff_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.q_stop_fetch",
        )
        if_pc_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "program_counter",
        )
        if_sel_nop_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "sel_nop",
        )
        if_raw_parcel_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_if_to_pd",
            IF_TO_PD_FIELDS,
            "raw_parcel",
        )
        if_ras_ckpt_tos_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_if_ras_checkpoint_tos"
        )
        if_ras_ckpt_vc_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_if_ras_checkpoint_valid_count",
        )
        pd_pc_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_pd_to_id",
            PD_TO_ID_FIELDS,
            "program_counter",
        )
        pd_instr_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_pd_to_id",
            PD_TO_ID_FIELDS,
            "instruction",
        )
        pd_ras_ckpt_tos_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_ras_checkpoint_tos"
        )
        pd_ras_ckpt_vc_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_ras_checkpoint_valid_count",
        )
        id_pc_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_id_to_ex",
            ID_TO_EX_FIELDS,
            "program_counter",
        )
        id_ras_ckpt_tos_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_ras_checkpoint_tos"
        )
        id_ras_ckpt_vc_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_ras_checkpoint_valid_count",
        )
        id_op_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_id_to_ex",
            ID_TO_EX_FIELDS,
            "instruction_operation",
        )
        # Integer register writes at commit, from the registered commit bus:
        # port 0 (slot 1 and the CSR writeback), then port 1 (slot 2), each
        # with its commit's PC.
        int_rf_write_ports = [
            (
                _get_signal(
                    dut,
                    f"cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port{port}_int_we",
                ),
                _get_signal(
                    dut,
                    f"cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port{port}_int_addr",
                ),
                _get_signal(
                    dut,
                    f"cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port{port}_int_data",
                ),
                _get_signal(
                    dut, f"cpu_and_memory_subsystem.cpu.hart.cpu_inst.{pc_tap}"
                ),
            )
            for port, pc_tap in (
                (0, "dbg_rob_commit_reg_pc"),
                (1, "dbg_rob_commit_2_reg_pc"),
            )
        ]
        # tomasulo_wrapper exposes the issue payload as one packed `o_rs_issue`
        # struct, so use the flat debug taps cpu_ooo maintains for it. There is
        # no debug tap for the issue source operands, so src1/src2 are not
        # traced.
        issue_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_valid"
        )
        issue_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_pc"
        )
        issue_pred_taken_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_issue_predicted_taken"
        )
        redirect_pc_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_commit_comb",
            COMMIT_FIELDS,
            "redirect_pc",
        )
        btb_update_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_btb_update"
        )
        btb_update_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_btb_update_pc"
        )
        btb_update_target_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_btb_update_target"
        )
        btb_update_taken_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_btb_update_taken"
        )
        btb_update_compressed_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_btb_update_compressed"
        )
        if_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.pc"
        )
        if_pc_reg_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.s1_pc"
        )
        if_raw_parcel_live_sig = if_raw_parcel_sig
        if_effective_instr_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.s1_instr",
        )
        if_sel_nop_live_sig = if_sel_nop_sig
        if_sel_compressed_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.s1_comp",
        )
        pending_prediction_active_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f1_src_btb_taken",
        )
        pending_prediction_fetch_holdoff_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f1_resteer",
        )
        if_use_instr_buffer_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.q_stop_fetch",
        )
        if_prev_compressed_lo_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f1_carry_hi_q",
        )
        pc_seq_next_pc_reg_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.pc_controller_inst.seq_next_pc",
        )
        pc_next_pc_reg_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.pc_controller_inst.next_pc",
        )
        ras_tos_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.u_ras.tos",
        )
        ras_valid_count_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.u_ras.valid_count",
        )
        ras_pending_pop_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.u_ras.pending_pop",
        )
        ras_do_push_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.u_ras.do_push",
        )
        ras_target_live_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.ras_top",
        )
        # IF's F0 speculative push/pop and link address for the RAS.
        ras_is_call_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f0_ras_push"
        )
        ras_is_return_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f0_ras_pop"
        )
        ras_link_address_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.f0_ras_link",
        )
        ras_misprediction_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_ex_comb_synth",
            FROM_EX_FIELDS,
            "ras_misprediction",
        )
        ras_restore_tos_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_ex_comb_synth",
            FROM_EX_FIELDS,
            "ras_restore_tos",
        )
        ras_restore_valid_count_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_ex_comb_synth",
            FROM_EX_FIELDS,
            "ras_restore_valid_count",
        )
        ras_pop_after_restore_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_ex_comb_synth",
            FROM_EX_FIELDS,
            "ras_pop_after_restore",
        )
        commit_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_valid"
        )
        commit_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_pc"
        )
        commit0_dest_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_dest_valid"
        )
        commit0_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_dest_rf"
        )
        commit0_dest_reg_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_dest_reg"
        )
        commit0_value_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_value"
        )
        commit1_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_valid"
        )
        commit1_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_pc"
        )
        commit1_dest_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_dest_valid"
        )
        commit1_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_dest_rf"
        )
        commit1_dest_reg_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_dest_reg"
        )
        commit1_value_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_value"
        )
        commit_is_return_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_is_return"
        )
        commit_is_call_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_is_call"
        )
        commit_checkpoint_id_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_checkpoint_id"
        )
        commit_has_checkpoint_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_has_checkpoint"
        )
        commit_predicted_taken_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_predicted_taken"
        )
        commit_branch_taken_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_branch_taken"
        )
        checkpoint_save_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_save"
        )
        checkpoint_id_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_id"
        )
        checkpoint_restore_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_restore"
        )
        checkpoint_restore_id_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_restore_id"
        )
        checkpoint_free_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_free"
        )
        checkpoint_free_id_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_free_id"
        )
        checkpoint_in_use_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_in_use"
        )
        checkpoint_available_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_available"
        )
        checkpoint_alloc_id_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_alloc_id"
        )
        checkpoint_flush_pending_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.checkpoint_flush_pending"
        )
        early_mispredict_pending_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.early_mispredict_pending"
        )
        mispredict_recovery_pending_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.mispredict_recovery_pending",
        )
        correct_branch_commit_pending_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.correct_branch_commit_pending",
        )
        flush_en_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.flush_en"
        )
        flush_tag_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.flush_tag"
        )
        commit_is_mret_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_commit",
            COMMIT_FIELDS,
            "is_mret",
        )
        branch_taken_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_ex_comb_synth",
            FROM_EX_FIELDS,
            "branch_taken",
        )
        branch_target_live_sig = _struct_field(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.from_ex_comb_synth",
            FROM_EX_FIELDS,
            "branch_target_address",
        )
        trap_taken_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_taken"
        )
        trap_taken_reg_dbg_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_trap_taken_q",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_taken_reg",
            ],
        )
        trap_cause_internal_live_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_trap_cause_internal",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_cause_internal",
            ],
        )
        mret_taken_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.mret_taken"
        )
        trap_target_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_target"
        )
        trap_pending_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_pending"
        )
        rob_trap_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_trap_pc"
        )
        trap_pc_internal_live_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_trap_pc_internal",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_trap_pc",
            ],
        )
        interrupt_resume_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_interrupt_resume_pc"
        )
        rob_trap_cause_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_trap_cause"
        )
        mret_start_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.mret_start"
        )
        csr_commit_fire_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_commit_fire"
        )
        csr_mtvec_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_mtvec"
        )
        csr_mepc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_mepc"
        )
        flush_all_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.flush_all"
        )
        port0_int_we_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port0_int_we",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port0_int_we",
            ],
        )
        port0_int_addr_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port0_int_addr",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port0_int_addr",
            ],
        )
        port0_int_data_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port0_int_data",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port0_int_data",
            ],
        )
        port1_int_we_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port1_int_we",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port1_int_we",
            ],
        )
        port1_int_addr_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port1_int_addr",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port1_int_addr",
            ],
        )
        port1_int_data_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port1_int_data",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port1_int_data",
            ],
        )
        rob_commit0_reg_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_valid"
        )
        rob_commit0_reg_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_pc"
        )
        rob_commit0_reg_dest_valid_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_dest_valid",
        )
        rob_commit0_reg_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_dest_rf"
        )
        rob_commit0_reg_dest_reg_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_dest_reg",
        )
        rob_commit1_reg_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_valid"
        )
        rob_commit1_reg_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_pc"
        )
        rob_commit1_reg_dest_valid_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_dest_valid",
        )
        rob_commit1_reg_dest_rf_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_dest_rf",
        )
        rob_commit1_reg_dest_reg_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_dest_reg",
        )
        flush_pipeline_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.flush_pipeline"
        )
        commit_is_misprediction_live_sig = _get_signal(dut, COMMIT_MISPREDICTION_PATH)
        pd_final_instruction_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_instr"
        )
        pd_program_counter_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_pc"
        )
        id_program_counter_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_pc"
        )
        id_is_mret_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_is_mret"
        )
        id_instruction_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_instr"
        )
        if_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_if_valid_q"
        )
        pd_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pd_valid_q"
        )
        id_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_id_valid"
        )
        post_flush_holdoff_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_post_flush_holdoff_q"
        )
        csr_in_flight_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_csr_in_flight"
        )
        pipeline_stall_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pipeline_stall"
        )
        pipeline_stall_registered_live_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_pipeline_stall_registered",
        )
        rob_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_full"
        )
        int_rs_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.int_rs_full"
        )
        mul_rs_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.mul_rs_full"
        )
        mem_rs_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.mem_rs_full"
        )
        fp_rs_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.fp_rs_full"
        )
        lq_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.lq_full"
        )
        sq_full_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.sq_full"
        )
        rob_alloc_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_alloc_valid"
        )
        rob_alloc_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_alloc_pc"
        )
        rob_alloc_is_csr_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_alloc_is_csr"
        )
        rob_alloc_is_mret_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_alloc_is_mret"
        )
        if_control_flow_holdoff_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.if_stage_inst.q_stop_fetch",
        )
        if app_name == "branch_pred_test":
            if control_flow_trace_label is None:
                control_flow_trace_label = "Branch_pred_test"
            if control_flow_trace_ranges is None:
                control_flow_trace_ranges = [(0x352, 0x358)]
        elif app_name == "ras_stress_test":
            if control_flow_trace_label is None:
                control_flow_trace_label = "RAS_stress_test"
            if control_flow_trace_ranges is None:
                control_flow_trace_ranges = [
                    (0x315C, 0x3194),
                    (0x3196, 0x32C2),
                    (0x353C, 0x35DC),
                ]

    if irq_precision_check:
        trap_taken_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_taken"
        )
        trap_taken_reg_dbg_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_trap_taken_q",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_taken_reg",
            ],
        )
        # The unregistered commit bus, for the event log.
        commit_valid_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_valid"
        )
        commit_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_pc"
        )
        commit0_dest_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_dest_valid"
        )
        commit0_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_dest_rf"
        )
        commit0_dest_reg_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_dest_reg"
        )
        commit0_value_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_value"
        )
        commit1_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_valid"
        )
        commit1_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_pc"
        )
        commit1_dest_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_dest_valid"
        )
        commit1_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_dest_rf"
        )
        commit1_dest_reg_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_dest_reg"
        )
        commit1_value_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_commit_2_value"
        )
        trap_cause_internal_live_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_trap_cause_internal",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.trap_cause_internal",
            ],
        )
        rob_trap_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_trap_pc"
        )
        trap_pc_internal_live_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_trap_pc_internal",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.rob_trap_pc",
            ],
        )
        interrupt_resume_pc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_interrupt_resume_pc"
        )
        csr_commit_fire_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_commit_fire"
        )
        csr_mepc_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_mepc"
        )
        flush_all_live_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.flush_all"
        )
        port0_int_we_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port0_int_we",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port0_int_we",
            ],
        )
        port0_int_addr_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port0_int_addr",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port0_int_addr",
            ],
        )
        port0_int_data_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port0_int_data",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port0_int_data",
            ],
        )
        port1_int_we_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port1_int_we",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port1_int_we",
            ],
        )
        port1_int_addr_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port1_int_addr",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port1_int_addr",
            ],
        )
        port1_int_data_sig = _first_signal(
            dut,
            [
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_port1_int_data",
                "cpu_and_memory_subsystem.cpu.hart.cpu_inst.port1_int_data",
            ],
        )
        rob_commit0_reg_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_valid"
        )
        rob_commit0_reg_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_pc"
        )
        rob_commit0_reg_dest_valid_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_dest_valid",
        )
        rob_commit0_reg_dest_rf_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_dest_rf"
        )
        rob_commit0_reg_dest_reg_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_reg_dest_reg",
        )
        rob_commit1_reg_valid_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_valid"
        )
        rob_commit1_reg_pc_sig = _get_signal(
            dut, "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_pc"
        )
        rob_commit1_reg_dest_valid_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_dest_valid",
        )
        rob_commit1_reg_dest_rf_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_dest_rf",
        )
        rob_commit1_reg_dest_reg_sig = _get_signal(
            dut,
            "cpu_and_memory_subsystem.cpu.hart.cpu_inst.dbg_rob_commit_2_reg_dest_reg",
        )
        _require_signals(
            "FROST_IRQ_PRECISION_CHECK",
            {
                "trap_taken": trap_taken_live_sig,
                "dbg_trap_taken_q": trap_taken_reg_dbg_sig,
                "dbg_trap_cause_internal": trap_cause_internal_live_sig,
                "dbg_trap_pc_internal": trap_pc_internal_live_sig,
                "rob_trap_pc": rob_trap_pc_live_sig,
                "dbg_interrupt_resume_pc": interrupt_resume_pc_live_sig,
                "csr_commit_fire": csr_commit_fire_live_sig,
                "csr_mepc": csr_mepc_live_sig,
                "flush_all": flush_all_live_sig,
                "dbg_commit_valid": commit_valid_live_sig,
                "dbg_commit_pc": commit_pc_live_sig,
                "dbg_commit_dest_valid": commit0_dest_valid_sig,
                "dbg_commit_dest_rf": commit0_dest_rf_sig,
                "dbg_commit_dest_reg": commit0_dest_reg_sig,
                "dbg_commit_value": commit0_value_sig,
                "dbg_commit_2_valid": commit1_valid_sig,
                "dbg_commit_2_pc": commit1_pc_sig,
                "dbg_commit_2_dest_valid": commit1_dest_valid_sig,
                "dbg_commit_2_dest_rf": commit1_dest_rf_sig,
                "dbg_commit_2_dest_reg": commit1_dest_reg_sig,
                "dbg_commit_2_value": commit1_value_sig,
                "dbg_port0_int_we": port0_int_we_sig,
                "dbg_port0_int_addr": port0_int_addr_sig,
                "dbg_port0_int_data": port0_int_data_sig,
                "dbg_port1_int_we": port1_int_we_sig,
                "dbg_port1_int_addr": port1_int_addr_sig,
                "dbg_port1_int_data": port1_int_data_sig,
                "dbg_rob_commit_reg_valid": rob_commit0_reg_valid_sig,
                "dbg_rob_commit_reg_pc": rob_commit0_reg_pc_sig,
                "dbg_rob_commit_reg_dest_valid": rob_commit0_reg_dest_valid_sig,
                "dbg_rob_commit_reg_dest_rf": rob_commit0_reg_dest_rf_sig,
                "dbg_rob_commit_reg_dest_reg": rob_commit0_reg_dest_reg_sig,
                "dbg_rob_commit_2_reg_valid": rob_commit1_reg_valid_sig,
                "dbg_rob_commit_2_reg_pc": rob_commit1_reg_pc_sig,
                "dbg_rob_commit_2_reg_dest_valid": rob_commit1_reg_dest_valid_sig,
                "dbg_rob_commit_2_reg_dest_rf": rob_commit1_reg_dest_rf_sig,
                "dbg_rob_commit_2_reg_dest_reg": rob_commit1_reg_dest_reg_sig,
            },
        )

    retired_pc_hist: Counter[int] = Counter()
    retired_mispredicts = 0
    last_progress_mispredicts = 0
    control_flow_debug_events: list[str] = []
    checkpoint_debug_events: list[str] = []
    special_issue_events: list[str] = []
    btb_update_events: list[str] = []
    coremark_return_events: list[str] = []
    coremark_matrix_events: list[str] = []
    special_issue_limit = 80
    control_flow_debug_limit = int(
        os.environ.get(
            "FROST_CONTROL_FLOW_TRACE_LIMIT",
            "260" if app_name == "ras_stress_test" else "260",
        )
    )
    coremark_return_limit = 32
    coremark_matrix_limit = 160
    target_pc_trace = (
        int(os.environ["FROST_TARGET_PC_TRACE"], 0)
        if os.environ.get("FROST_TARGET_PC_TRACE")
        else None
    )
    target_pc_events: list[str] = []
    checkpoint_trace_enabled = os.environ.get("FROST_CHECKPOINT_TRACE") == "1"
    checkpoint_trace_limit = int(os.environ.get("FROST_CHECKPOINT_TRACE_LIMIT", "320"))
    trace_start_cycle = int(os.environ.get("FROST_TRACE_START_CYCLE", "0"))
    last_checkpoint_in_use = None
    last_rat_a0_state = None
    last_x2_commit = None
    last_x2_commit_pc = None
    last_x2_raw_commit = None
    last_x2_raw_commit_pc = None
    last_x5_commit = None
    last_x8_commit = None
    last_x9_commit = None
    last_x10_commit = None
    last_x11_commit = None
    last_x18_commit = None
    last_x19_commit = None
    control_flow_trace_enabled = True
    retire_only_trace = os.environ.get("FROST_CONTROL_FLOW_RETIRE_ONLY") == "1"
    ras_transition_trace_active = True
    irq_precision_callee_range: tuple[int, int] | None = None
    irq_precision_callee_body = 0
    external_irq_range: tuple[int, int] | None = None
    external_irq_active = False
    external_irq_hold_remaining = 0
    external_irq_pulses = 0
    external_irq_armed = True
    if irq_precision_check:
        irq_callee_symbol = os.environ.get(
            "FROST_IRQ_CALLEE_SYMBOL", "irq_stack_slot_callee"
        )
        irq_symbol_ranges = _load_symbol_ranges([irq_callee_symbol], app_name)
        irq_precision_callee_range = irq_symbol_ranges.get(irq_callee_symbol)
        if irq_precision_callee_range is not None:
            lo, hi = irq_precision_callee_range
            # The stack-pointer rule starts after the callee's first
            # instruction, its sp adjustment, which may be compressed.
            callee_code = _load_symbol_machine_code(irq_callee_symbol, app_name)
            irq_precision_callee_body = lo + callee_code.get(lo, (0, 32))[1] // 8
            cocotb.log.info(
                f"IRQ precision callee window {irq_callee_symbol}: "
                f"[0x{lo:08x}, 0x{hi:08x}), body from "
                f"0x{irq_precision_callee_body:08x}"
            )
    if external_irq_enabled and external_irq_symbol is not None:
        ext_irq_pin = (
            dut.i_external_interrupt
            if os.environ.get("FROST_SELECTIVE_VISIBILITY") == "1"
            else getattr(dut, "i_external_interrupt", None)
        )
        _require_signals(
            "FROST_EXTERNAL_IRQ_SYMBOL",
            {
                "dbg_commit_valid": retire_sig,
                "dbg_commit_pc": retire_pc_sig,
                "i_external_interrupt": ext_irq_pin,
            },
        )
        external_symbol_ranges = _load_symbol_ranges([external_irq_symbol], app_name)
        external_irq_range = external_symbol_ranges.get(external_irq_symbol)
        if external_irq_range is None:
            raise AssertionError(
                f"FROST_EXTERNAL_IRQ_SYMBOL={external_irq_symbol!r} not found"
            )
        lo, hi = external_irq_range
        cocotb.log.info(
            f"External IRQ injector armed for {external_irq_symbol}: "
            f"[0x{lo:08x}, 0x{hi:08x}) offset=0x{external_irq_offset:x} "
            f"max_pulses={external_irq_max_pulses}"
        )

    def in_trace_window(pc: int | None) -> bool:
        if pc is None or control_flow_trace_ranges is None:
            return False
        return any(lo <= pc <= hi for lo, hi in control_flow_trace_ranges)

    def in_coremark_matrix_window(pc: int | None) -> bool:
        if pc is None:
            return False
        return any(lo <= pc < hi for lo, hi in coremark_symbol_ranges.values())

    def coremark_symbol_name_for_pc(pc: int | None) -> str:
        if pc is None:
            return "-"
        for symbol_name, (lo, hi) in coremark_symbol_ranges.items():
            if lo <= pc < hi:
                return symbol_name
        return "-"

    def commit_writes_x1_x2_at_pc(
        valid_sig: Any | None,
        pc_sig: Any | None,
        dest_valid_sig: Any | None,
        dest_rf_sig: Any | None,
        dest_reg_sig: Any | None,
        trap_pc: int | None,
    ) -> bool:
        if trap_pc is None:
            return False
        dest_reg = _read_int(dest_reg_sig)
        return (
            bool(_read_bool(valid_sig))
            and bool(_read_bool(dest_valid_sig))
            and not bool(_read_bool(dest_rf_sig))
            and dest_reg in {1, 2}
            and _read_int(pc_sig) == trap_pc
        )

    def sample_coremark_retire_trace(cycle_number: int, slot1_pc: int) -> None:
        """Write one line per commit this cycle inside the traced function.

        Slot 1 is the ROB head, and slot 2 (head+1) retires only together with
        it. mispred marks a mispredicted branch, whichever recovery redirected
        it, and early marks one that early recovery redirected at execute.
        Slot 2 never holds a mispredicted branch, so the ROB zeroes its
        misprediction and predicted_taken fields; a slot-2 branch went the way
        it was predicted, so its pred_taken is its branch_taken.
        """
        nonlocal coremark_retire_trace_count
        assert coremark_retire_trace_file is not None
        assert coremark_retire_commits is not None
        assert coremark_matrix_base_pc is not None
        assert coremark_matrix_last_pc is not None
        commits = [(1, slot1_pc)]
        if _read_bool(coremark_retire_slot2_valid_sig):
            slot2_pc = _read_int(coremark_retire_slot2_pc_sig)
            if slot2_pc is not None:
                commits.append((2, slot2_pc))
        for slot, pc in commits:
            if (
                not coremark_matrix_base_pc <= pc <= coremark_matrix_last_pc
                or coremark_retire_trace_count >= coremark_retire_trace_limit
            ):
                continue
            commit = coremark_retire_commits[slot - 1]
            packed = commit.read()
            if packed is None:
                raise AssertionError(
                    f"Retire trace: the slot-{slot} commit bus is unresolvable "
                    f"at cycle={cycle_number}"
                )
            branch_taken = commit.field(packed, "branch_taken")
            predicted_taken = (
                commit.field(packed, "predicted_taken") if slot == 1 else branch_taken
            )
            coremark_retire_trace_file.write(
                f"cycle={cycle_number} slot={slot} pc=0x{pc:08x} "
                f"off=0x{(pc - coremark_matrix_base_pc):04x} "
                f"mispred={commit.field(packed, 'misprediction')} "
                f"early={commit.field(packed, 'early_recovered')} "
                f"pred_taken={predicted_taken} branch_taken={branch_taken}\n"
            )
            coremark_retire_trace_count += 1

    def close_coremark_retire_trace() -> None:
        if coremark_retire_trace_file is None:
            return
        coremark_retire_trace_file.close()
        cocotb.log.info(
            f"Run {run_number}: wrote {coremark_retire_trace_count} retire samples "
            f"of {coremark_retire_trace_symbol} to {coremark_retire_trace_path}"
        )

    # Writeback ports whose x2 writes the IRQ precision check and the traces
    # follow; a port without a write-enable tap never writes.
    x2_writeback_ports = [
        port
        for port in (
            (
                port0_int_we_sig,
                port0_int_addr_sig,
                port0_int_data_sig,
                rob_commit0_reg_pc_sig,
            ),
            (
                port1_int_we_sig,
                port1_int_addr_sig,
                port1_int_data_sig,
                rob_commit1_reg_pc_sig,
            ),
        )
        if port[0] is not None
    ]
    fatal_line = FATAL_WRITEBACK_LINES.get(app_name) if app_name else None
    # The UART output only grows during a run, so the marker checks can only
    # change in a cycle that added to it. Once <<EXPECT_FATAL>> is out, the
    # fatal-stop check runs every cycle.
    checked_output_length = -1
    expect_fatal = False
    clock_edge = RisingEdge(cpu_clock(dut))
    for cycle in range(max_cycles):
        await clock_edge
        if walk_watch is not None and not int(walk_watch.cpu.rst_self.value):
            walk_watch.sample()
        if mret_watch is not None:
            mret_watch.sample()
        if fefuzz_activity is not None:
            fefuzz_activity.sample()
        if external_irq_enabled and hasattr(dut, "i_external_interrupt"):
            if external_irq_active:
                if external_irq_hold_remaining > 0:
                    external_irq_hold_remaining -= 1
                if trap_taken_live_sig is not None and bool(
                    _read_bool(trap_taken_live_sig)
                ):
                    external_irq_hold_remaining = 0
                if external_irq_hold_remaining == 0:
                    dut.i_external_interrupt.value = 0
                    external_irq_active = False
                    external_irq_armed = False

            if (
                not external_irq_active
                and external_irq_armed
                and external_irq_range is not None
                and external_irq_pulses < external_irq_max_pulses
            ):
                retire_valid = bool(_read_bool(retire_sig))
                retire_pc = _read_int(retire_pc_sig)
                lo, hi = external_irq_range
                trigger_pc = lo + external_irq_offset
                if (
                    retire_valid
                    and retire_pc is not None
                    and trigger_pc <= retire_pc < hi
                ):
                    dut.i_external_interrupt.value = 1
                    external_irq_active = True
                    external_irq_hold_remaining = max(1, external_irq_hold_cycles)
                    external_irq_pulses += 1
                    cocotb.log.info(
                        f"External IRQ pulse {external_irq_pulses} at "
                        f"cycle={cycle + 1} retire_pc=0x{retire_pc:08x}"
                    )

            if (
                not external_irq_armed
                and external_irq_range is not None
                and external_irq_pulses < external_irq_max_pulses
            ):
                retire_pc = _read_int(retire_pc_sig)
                lo, hi = external_irq_range
                if retire_pc is None or not (lo <= retire_pc < hi):
                    external_irq_armed = True

        if irq_precision_check:
            raw_x2_events = []
            for (
                valid_sig,
                commit_pc_sig,
                dest_valid_sig,
                dest_rf_sig,
                dest_reg_sig,
                value_sig,
            ) in (
                (
                    commit_valid_live_sig,
                    commit_pc_live_sig,
                    commit0_dest_valid_sig,
                    commit0_dest_rf_sig,
                    commit0_dest_reg_sig,
                    commit0_value_sig,
                ),
                (
                    commit1_valid_sig,
                    commit1_pc_sig,
                    commit1_dest_valid_sig,
                    commit1_dest_rf_sig,
                    commit1_dest_reg_sig,
                    commit1_value_sig,
                ),
            ):
                if (
                    bool(_read_bool(valid_sig))
                    and bool(_read_bool(dest_valid_sig))
                    and not bool(_read_bool(dest_rf_sig))
                    and _read_int(dest_reg_sig) == 2
                ):
                    value = _read_int(value_sig)
                    pc = _read_int(commit_pc_sig)
                    last_x2_raw_commit = value
                    last_x2_raw_commit_pc = pc
                    raw_x2_events.append(f"0x{(value or 0):08x}@0x{(pc or 0):08x}")

            current_x2_commit = last_x2_commit
            current_x2_commit_pc = last_x2_commit_pc
            wb_x2_events = []
            for port_name, we_sig, addr_sig, data_sig, commit_pc_sig in (
                (
                    "p0",
                    port0_int_we_sig,
                    port0_int_addr_sig,
                    port0_int_data_sig,
                    rob_commit0_reg_pc_sig,
                ),
                (
                    "p1",
                    port1_int_we_sig,
                    port1_int_addr_sig,
                    port1_int_data_sig,
                    rob_commit1_reg_pc_sig,
                ),
            ):
                if bool(_read_bool(we_sig)) and _read_int(addr_sig) == 2:
                    value = _read_int(data_sig)
                    pc = _read_int(commit_pc_sig)
                    current_x2_commit = value
                    current_x2_commit_pc = pc
                    wb_x2_events.append(
                        f"{port_name}=0x{(value or 0):08x}@0x{(pc or 0):08x}"
                    )

            # The take-cycle state is read only when an interrupt is taken,
            # which keeps the check's per-cycle cost to a few handles.
            trap = bool(_read_bool(trap_taken_live_sig))
            trap_cause = _read_int(trap_cause_internal_live_sig) if trap else None
            is_irq = bool((trap_cause or 0) & MCAUSE_INTERRUPT_BIT)
            if is_irq:
                irq_take_count += 1
                trap_q = bool(_read_bool(trap_taken_reg_dbg_sig))
                flush_all = bool(_read_bool(flush_all_live_sig))
                trap_pc = _read_int(trap_pc_internal_live_sig)
                rob_trap_pc = _read_int(rob_trap_pc_live_sig)
                interrupt_resume_pc = _read_int(interrupt_resume_pc_live_sig)
                c0_valid = bool(_read_bool(commit_valid_live_sig))
                c1_valid = bool(_read_bool(commit1_valid_sig))
                c0_pc = _read_int(commit_pc_live_sig)
                c1_pc = _read_int(commit1_pc_sig)
                reg0_sensitive = commit_writes_x1_x2_at_pc(
                    rob_commit0_reg_valid_sig,
                    rob_commit0_reg_pc_sig,
                    rob_commit0_reg_dest_valid_sig,
                    rob_commit0_reg_dest_rf_sig,
                    rob_commit0_reg_dest_reg_sig,
                    trap_pc,
                )
                reg1_sensitive = commit_writes_x1_x2_at_pc(
                    rob_commit1_reg_valid_sig,
                    rob_commit1_reg_pc_sig,
                    rob_commit1_reg_dest_valid_sig,
                    rob_commit1_reg_dest_rf_sig,
                    rob_commit1_reg_dest_reg_sig,
                    trap_pc,
                )

                stale_sp_body = False
                if trap_pc is not None and irq_precision_callee_range:
                    callee_lo, callee_hi = irq_precision_callee_range
                    x2_from_callee = (
                        current_x2_commit_pc is not None
                        and callee_lo <= current_x2_commit_pc < callee_hi
                    )
                    stale_sp_body = (
                        irq_precision_callee_body <= trap_pc < callee_hi
                        and not x2_from_callee
                    )

                event = (
                    f"IRQ precision event cycle={cycle + 1} "
                    f"cause=0x{(trap_cause or 0):08x} trap_pc=0x{(trap_pc or 0):08x} "
                    f"rob_pc=0x{(rob_trap_pc or 0):08x} "
                    f"resume_pc=0x{(interrupt_resume_pc or 0):08x} "
                    f"c0={int(c0_valid)} pc0=0x{(c0_pc or 0):08x} "
                    f"rd0={_read_int(commit0_dest_reg_sig)} "
                    f"c1={int(c1_valid)} pc1=0x{(c1_pc or 0):08x} "
                    f"rd1={_read_int(commit1_dest_reg_sig)} "
                    f"p0we={int(bool(_read_bool(port0_int_we_sig)))} "
                    f"p0a={_read_int(port0_int_addr_sig)} "
                    f"p0d=0x{(_read_int(port0_int_data_sig) or 0):08x} "
                    f"p0pc=0x{(_read_int(rob_commit0_reg_pc_sig) or 0):08x} "
                    f"p1we={int(bool(_read_bool(port1_int_we_sig)))} "
                    f"p1a={_read_int(port1_int_addr_sig)} "
                    f"p1d=0x{(_read_int(port1_int_data_sig) or 0):08x} "
                    f"p1pc=0x{(_read_int(rob_commit1_reg_pc_sig) or 0):08x} "
                    f"csr_fire={int(bool(_read_bool(csr_commit_fire_live_sig)))} "
                    f"trap_q={int(trap_q)} flush_all={int(flush_all)} "
                    f"mepc=0x{(_read_int(csr_mepc_live_sig) or 0):08x} "
                    f"last_x2_arch=0x{(current_x2_commit or 0):08x} "
                    f"last_x2_arch_pc=0x{(current_x2_commit_pc or 0):08x} "
                    f"last_x2_raw=0x{(last_x2_raw_commit or 0):08x} "
                    f"last_x2_raw_pc=0x{(last_x2_raw_commit_pc or 0):08x} "
                    f"raw_x2_now={','.join(raw_x2_events) or '-'} "
                    f"wb_x2_now={','.join(wb_x2_events) or '-'}"
                )
                if len(irq_precision_events) < irq_precision_event_limit:
                    irq_precision_events.append(event)
                    cocotb.log.info(event)

                # Check registered commits, which commit_bus_pipeline masks
                # during a full flush. A registered commit has already
                # advanced interrupt_resume_pc. PC equality can still flag a
                # valid take in a one- or two-instruction loop whose first
                # instruction writes x1 or x2.
                sensitive_pc_write = reg0_sensitive or reg1_sensitive
                if irq_precision_strict and (sensitive_pc_write or stale_sp_body):
                    raise AssertionError(
                        "IRQ precision violation: "
                        f"x1_x2_same_pc={sensitive_pc_write} "
                        f"stale_sp_body={stale_sp_body}; {event}"
                    )

            if irq_low_ra_assert:
                low_ra_events = []
                for port_name, we_sig, addr_sig, data_sig in (
                    ("p0", port0_int_we_sig, port0_int_addr_sig, port0_int_data_sig),
                    ("p1", port1_int_we_sig, port1_int_addr_sig, port1_int_data_sig),
                ):
                    if bool(_read_bool(we_sig)) and _read_int(addr_sig) == 1:
                        data_value = _read_int(data_sig)
                        if data_value is not None and data_value < 0x1000:
                            low_ra_events.append(f"{port_name}=0x{data_value:08x}")
                if low_ra_events:
                    cause_now = _read_int(trap_cause_internal_live_sig) or 0
                    raise AssertionError(
                        "Low RA writeback under IRQ monitor: "
                        f"cycle={cycle + 1} {' '.join(low_ra_events)} "
                        f"trap={int(trap)} "
                        f"irq={int(bool(cause_now & MCAUSE_INTERRUPT_BIT))} "
                        f"cause=0x{cause_now:08x} "
                        f"trap_pc=0x{(_read_int(trap_pc_internal_live_sig) or 0):08x} "
                        f"mepc=0x{(_read_int(csr_mepc_live_sig) or 0):08x}"
                    )

        for we_sig, addr_sig, data_sig, commit_pc_sig in x2_writeback_ports:
            if bool(_read_bool(we_sig)) and _read_int(addr_sig) == 2:
                last_x2_commit = _read_int(data_sig)
                last_x2_commit_pc = _read_int(commit_pc_sig)

        for (
            write_we_sig,
            write_addr_sig,
            write_data_sig,
            write_pc_sig,
        ) in int_rf_write_ports:
            if not _read_bool(write_we_sig):
                continue
            commit_addr = _read_int(write_addr_sig)
            commit_data = _read_int(write_data_sig)
            if commit_addr == 2:
                last_x2_commit = commit_data
            elif commit_addr == 5:
                last_x5_commit = commit_data
            elif commit_addr == 8:
                last_x8_commit = commit_data
            elif commit_addr == 9:
                last_x9_commit = commit_data
            elif commit_addr == 10:
                last_x10_commit = commit_data
            elif commit_addr == 11:
                last_x11_commit = commit_data
            elif commit_addr == 18:
                last_x18_commit = commit_data
            elif commit_addr == 19:
                last_x19_commit = commit_data
            if (
                control_flow_trace_label is not None
                and commit_addr == 13
                and len(control_flow_debug_events) < control_flow_debug_limit
            ):
                commit_pc = _read_int(write_pc_sig)
                if in_trace_window(commit_pc):
                    control_flow_debug_events.append(
                        "wrx13  "
                        f"cycle={cycle + 1} "
                        f"data=0x{(commit_data or 0):08x} "
                        f"commit_pc=0x{(commit_pc or 0):08x}"
                    )
        # Slot 2 commits only beside slot 1. It counts toward the progress
        # line and the PC histogram; the traces below follow slot 1.
        if _read_bool(retire_2_sig):
            retired_count += 1
            retire_2_pc = _read_int(retire_2_pc_sig)
            if retire_2_pc is not None:
                retired_pc_hist[retire_2_pc] += 1
        if _read_bool(retire_sig):
            retired_count += 1
            retire_pc = _read_int(retire_pc_sig)
            if retire_pc is not None:
                retired_pc_hist[retire_pc] += 1
                if (
                    coremark_retire_trace_file is not None
                    and coremark_retire_trace_count < coremark_retire_trace_limit
                ):
                    sample_coremark_retire_trace(cycle + 1, retire_pc)
                if (
                    is_coremark_like
                    and len(coremark_return_events) < coremark_return_limit
                ):
                    return_name = coremark_symbol_name_for_pc(retire_pc)
                    if return_name != "-":
                        coremark_return_events.append(
                            f"cycle={cycle + 1} sym={return_name} "
                            f"pc=0x{retire_pc:08x} "
                            f"a0=0x{(last_x10_commit or 0):08x} "
                            f"a1=0x{(last_x11_commit or 0):08x} "
                            f"x19=0x{(last_x19_commit or 0):08x}"
                        )
            if _read_bool(retire_mispredict_sig):
                retired_mispredicts += 1
            if target_pc_trace is not None and len(target_pc_events) < 128:
                if retire_pc == target_pc_trace:
                    target_pc_events.append(
                        "retire   "
                        f"cycle={cycle + 1} pc=0x{target_pc_trace:08x} "
                        f"mispred={_read_bool(retire_mispredict_sig)} "
                        f"a0_valid={_read_bool(rat_a0_valid_sig)} "
                        f"a0_tag={_read_int(rat_a0_tag_sig)}"
                    )
                if (
                    _read_bool(head_valid_live_sig)
                    and _read_int(head_pc_live_sig) == target_pc_trace
                ):
                    target_pc_events.append(
                        "head     "
                        f"cycle={cycle + 1} pc=0x{target_pc_trace:08x} "
                        f"done={_read_bool(head_done_live_sig)} "
                        f"tag={_read_int(head_tag_live_sig)} "
                        f"a0_valid={_read_bool(rat_a0_valid_sig)} "
                        f"a0_tag={_read_int(rat_a0_tag_sig)}"
                    )
            if (
                control_flow_trace_label is not None
                and control_flow_trace_enabled
                and ras_transition_trace_active
                and in_trace_window(retire_pc)
                and len(control_flow_debug_events) < control_flow_debug_limit
            ):
                pc = _read_int(pc_sig)
                control_flow_debug_events.append(
                    "retire "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x5={last_x5_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x11={last_x11_commit} "
                    f"x19={last_x19_commit} "
                    f"retire_pc=0x{retire_pc:08x} "
                    f"fetch_pc=0x{(pc or 0):08x} "
                    f"pred_off={_read_bool(branch_pred_off_sig)} "
                    f"cf_hold={_read_bool(if_control_flow_holdoff_sig)} "
                    f"br_taken={_read_bool(branch_taken_live_sig)} "
                    f"br_target=0x{(_read_int(branch_target_live_sig) or 0):08x} "
                    f"btb_hit={_read_bool(btb_hit_sig)} "
                    f"btb_pred_taken={_read_bool(btb_pred_taken_sig)} "
                    f"pred_used={_read_bool(pred_used_sig)} "
                    f"pred_holdoff={_read_bool(pred_holdoff_sig)} "
                    f"mispredict={_read_bool(retire_mispredict_sig)} "
                    f"redirect_pc=0x{(_read_int(redirect_pc_sig) or 0):08x}"
                )

        if target_pc_trace is not None and len(target_pc_events) < 128:
            rat_a0_state = (
                _read_bool(rat_a0_valid_sig),
                _read_int(rat_a0_tag_sig),
            )
            if cycle + 1 >= trace_start_cycle and rat_a0_state != last_rat_a0_state:
                target_pc_events.append(
                    "a0state  "
                    f"cycle={cycle + 1} "
                    f"a0_valid={rat_a0_state[0]} "
                    f"a0_tag={rat_a0_state[1]} "
                    f"last_alloc_pc=0x{(_read_int(last_a0_alloc_pc_sig) or 0):08x} "
                    f"last_alloc_tag={_read_int(last_a0_alloc_tag_sig)}"
                )
            last_rat_a0_state = rat_a0_state
            if _read_bool(rs_dispatch_valid_live_sig):
                dispatch_pc = _read_int(rs_dispatch_pc_live_sig)
                if dispatch_pc == target_pc_trace:
                    target_pc_events.append(
                        "dispatch "
                        f"cycle={cycle + 1} "
                        f"pc=0x{dispatch_pc:08x} "
                        f"rob_tag={_read_int(rs_dispatch_rob_tag_live_sig)} "
                        f"s1_ready={_read_bool(rs_dispatch_src1_ready_live_sig)} "
                        f"s1_tag={_read_int(rs_dispatch_src1_tag_live_sig)} "
                        f"s2_ready={_read_bool(rs_dispatch_src2_ready_live_sig)} "
                        f"s2_tag={_read_int(rs_dispatch_src2_tag_live_sig)} "
                        f"a0_valid={_read_bool(rat_a0_valid_sig)} "
                        f"a0_tag={_read_int(rat_a0_tag_sig)}"
                    )
            if (
                _read_bool(issue_valid_live_sig)
                and _read_int(issue_pc_live_sig) == target_pc_trace
            ):
                target_pc_events.append(
                    "issue    "
                    f"cycle={cycle + 1} pc=0x{target_pc_trace:08x} "
                    f"a0_valid={_read_bool(rat_a0_valid_sig)} "
                    f"a0_tag={_read_int(rat_a0_tag_sig)}"
                )
            if cycle + 1 >= trace_start_cycle:
                if _read_bool(rat_a0_alloc_hit_sig):
                    target_pc_events.append(
                        "a0alloc  "
                        f"cycle={cycle + 1} "
                        f"pc=0x{(_read_int(rob_alloc_pc_live_sig) or 0):08x} "
                        f"rat_v={_read_bool(rat_alloc_valid_sig)} "
                        f"rat_rf={_read_bool(rat_alloc_dest_rf_sig)} "
                        f"rat_reg={_read_int(rat_alloc_dest_reg_sig)} "
                        f"rat_tag={_read_int(rat_alloc_rob_tag_sig)} "
                        f"a0_valid={_read_bool(rat_a0_valid_sig)} "
                        f"a0_tag={_read_int(rat_a0_tag_sig)}"
                    )
                if _read_bool(rat_a0_commit_hit_sig):
                    target_pc_events.append(
                        "a0commit "
                        f"cycle={cycle + 1} "
                        f"tag_match={_read_bool(rat_a0_commit_tag_match_sig)} "
                        f"a0_valid={_read_bool(rat_a0_valid_sig)} "
                        f"a0_tag={_read_int(rat_a0_tag_sig)}"
                    )

        if capture_service is not None:
            capture_service.sample(cycle)
        if calibration is not None:
            calibration.sample(cycle)

        if (
            coremark_if_check_enabled
            and coremark_if_check_slot2 is not None
            and coremark_if_check_rvc_expand is not None
            and _read_bool(coremark_if_check_alloc_sig)
        ):
            # A queued taken transfer can enter the traced function in
            # slot 2 from any PC. Check each dispatched instruction at its
            # own address, including a target paired with a jump.
            # Compare compressed parcels after rvc_expand. This assumes
            # CoreMark takes no fetch faults and dispatches the word at its PC.
            slot1_pc = _read_int(id_pc_sig)
            dispatched = [(1, slot1_pc, _read_int(id_instr_sig))]
            slot2 = coremark_if_check_slot2
            packet_2 = slot2.read()
            if packet_2 is None:
                raise AssertionError(
                    f"CoreMark IF check: from_id_to_ex_2 is unresolvable at "
                    f"cycle={cycle + 1}"
                )
            if slot2.field(packet_2, "is_real"):
                dispatched.append(
                    (
                        2,
                        slot2.field(packet_2, "program_counter"),
                        slot2.field(packet_2, "instruction"),
                    )
                )
            for slot, dispatch_pc, dispatch_instr in dispatched:
                if dispatch_pc is None:
                    continue
                expected = coremark_matrix_expected.get(dispatch_pc)
                if expected is None:
                    continue
                word, width = expected
                if width == 16:
                    expected_instr = coremark_if_check_rvc_expand(word)[0]
                    sw_s_text = f"0x{word:04x}, which expands to 0x{expected_instr:08x}"
                    coremark_if_check_compressed += 1
                else:
                    expected_instr = word
                    sw_s_text = f"0x{word:08x}"
                coremark_if_check_count += 1
                if dispatch_instr != expected_instr:
                    raise AssertionError(
                        f"CoreMark IF check mismatch at cycle={cycle + 1}: "
                        f"dispatch slot {slot} pc=0x{dispatch_pc:08x} holds "
                        f"0x{(dispatch_instr or 0):08x}, sw.S has {sw_s_text}"
                    )

        # Without the symbol ranges no PC is in the window.
        if (
            is_coremark_like
            and coremark_symbol_ranges
            and len(coremark_matrix_events) < coremark_matrix_limit
        ):
            if_pc = _read_int(if_pc_sig)
            pd_pc = _read_int(pd_pc_sig)
            id_pc = _read_int(id_pc_sig)
            issue_pc = _read_int(issue_pc_sig) if _read_bool(issue_valid_sig) else None
            retire_pc = _read_int(retire_pc_sig) if _read_bool(retire_sig) else None
            if any(
                in_coremark_matrix_window(stage_pc)
                for stage_pc in (if_pc, pd_pc, id_pc, issue_pc, retire_pc)
            ):
                coremark_matrix_events.append(
                    f"cycle={cycle + 1} "
                    f"if={coremark_symbol_name_for_pc(if_pc)}:0x{(if_pc or 0):08x} "
                    f"nop={int(bool(_read_bool(if_sel_nop_sig)))} "
                    f"raw=0x{(_read_int(if_raw_parcel_sig) or 0):04x} "
                    f"pd={coremark_symbol_name_for_pc(pd_pc)}:0x{(pd_pc or 0):08x} "
                    f"insn=0x{(_read_int(pd_instr_sig) or 0):08x} "
                    f"id={coremark_symbol_name_for_pc(id_pc)}:0x{(id_pc or 0):08x} "
                    f"op={_read_int(id_op_sig)} "
                    f"issue_v={int(bool(_read_bool(issue_valid_sig)))} "
                    f"issue={coremark_symbol_name_for_pc(issue_pc)}:0x{(issue_pc or 0):08x} "
                    f"retire_v={int(bool(_read_bool(retire_sig)))} "
                    f"retire={coremark_symbol_name_for_pc(retire_pc)}:0x{(retire_pc or 0):08x} "
                    f"x10=0x{(last_x10_commit or 0):08x} "
                    f"x11=0x{(last_x11_commit or 0):08x}"
                )

        if (
            app_name == "ras_stress_test"
            and ras_transition_trace_active
            and _read_bool(issue_valid_sig)
            and _read_int(issue_pc_sig)
            in {
                0x3174,
                0x3176,
                0x317C,
                0x318E,
                0x3194,
                0x31C2,
                0x31CA,
                0x31DE,
                0x31F2,
                0x3204,
                0x3218,
                0x322C,
                0x3240,
                0x3254,
                0x3266,
                0x327A,
                0x3290,
                0x32A2,
                0x353C,
                0x3542,
                0x3552,
                0x3562,
                0x3572,
            }
            and len(special_issue_events) < special_issue_limit
        ):
            special_issue_events.append(
                "issue* "
                f"cycle={cycle + 1} "
                f"x2={last_x2_commit} "
                f"x5={last_x5_commit} "
                f"x8={last_x8_commit} "
                f"x9={last_x9_commit} "
                f"x10={last_x10_commit} "
                f"x11={last_x11_commit} "
                f"x19={last_x19_commit} "
                f"pc=0x{(_read_int(issue_pc_sig) or 0):08x} "
                f"pred_taken={_read_bool(issue_pred_taken_sig)}"
            )

        if app_name == "ras_stress_test" and _read_bool(btb_update_sig):
            update_pc = _read_int(btb_update_pc_sig)
            if update_pc in {
                0x3174,
                0x3176,
                0x317C,
                0x318E,
                0x3194,
                0x31C2,
                0x31CA,
                0x31DE,
                0x31F2,
                0x3204,
                0x3218,
                0x322C,
                0x3240,
                0x3254,
                0x3266,
                0x327A,
                0x3290,
                0x32A2,
                0x353C,
                0x3542,
                0x3546,
                0x3550,
                0x3552,
                0x3556,
                0x3558,
                0x3562,
            }:
                btb_update_events.append(
                    "btbupd* "
                    f"cycle={cycle + 1} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"pc=0x{(update_pc or 0):08x} "
                    f"tgt=0x{(_read_int(btb_update_target_sig) or 0):08x} "
                    f"taken={_read_bool(btb_update_taken_sig)} "
                    f"comp={_read_bool(btb_update_compressed_sig)}"
                )

        if (
            checkpoint_trace_enabled
            and cycle + 1 >= trace_start_cycle
            and len(checkpoint_debug_events) < checkpoint_trace_limit
        ):
            checkpoint_in_use = _read_int(checkpoint_in_use_sig)
            checkpoint_event = (
                _read_bool(checkpoint_save_sig)
                or _read_bool(checkpoint_restore_sig)
                or _read_bool(checkpoint_free_sig)
                or (checkpoint_in_use != last_checkpoint_in_use)
            )
            if checkpoint_event:
                event = (
                    "ckpt   "
                    f"cycle={cycle + 1} "
                    f"in_use=0b{(checkpoint_in_use or 0):0{CHECKPOINT_TRACE_WIDTH}b} "
                    f"avail={_read_bool(checkpoint_available_sig)} "
                    f"alloc_id={_read_int(checkpoint_alloc_id_sig)} "
                    f"save={_read_bool(checkpoint_save_sig)} "
                    f"save_id={_read_int(checkpoint_id_sig)} "
                    f"restore={_read_bool(checkpoint_restore_sig)} "
                    f"restore_id={_read_int(checkpoint_restore_id_sig)} "
                    f"free={_read_bool(checkpoint_free_sig)} "
                    f"free_id={_read_int(checkpoint_free_id_sig)} "
                    f"flush_pend=0b{(_read_int(checkpoint_flush_pending_sig) or 0):0{CHECKPOINT_TRACE_WIDTH}b} "
                    f"early_recov={_read_bool(early_mispredict_pending_sig)} "
                    f"commit_recov={_read_bool(mispredict_recovery_pending_sig)} "
                    f"correct_commit={_read_bool(correct_branch_commit_pending_sig)} "
                    f"flush_en={_read_bool(flush_en_live_sig)} "
                    f"flush_tag={_read_int(flush_tag_live_sig)} "
                    f"commit_pc=0x{(_read_int(commit_pc_live_sig) or 0):08x} "
                    f"commit_ckpt={_read_int(commit_checkpoint_id_live_sig)} "
                    f"commit_has_ckpt={_read_bool(commit_has_checkpoint_live_sig)}"
                )
                checkpoint_debug_events.append(event)
                cocotb.log.info(event)
            last_checkpoint_in_use = checkpoint_in_use

        if (
            control_flow_trace_label is not None
            and control_flow_trace_enabled
            and ras_transition_trace_active
            and len(control_flow_debug_events) < control_flow_debug_limit
            and not retire_only_trace
        ):
            issue_pc = _read_int(issue_pc_sig) if _read_bool(issue_valid_sig) else None
            if in_trace_window(issue_pc):
                control_flow_debug_events.append(
                    "issue  "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x5={last_x5_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x11={last_x11_commit} "
                    f"x19={last_x19_commit} "
                    f"pc=0x{(issue_pc or 0):08x} "
                    f"pred_taken={_read_bool(issue_pred_taken_sig)}"
                )
            update_pc = _read_int(btb_update_pc_sig)
            if _read_bool(btb_update_sig) and in_trace_window(update_pc):
                control_flow_debug_events.append(
                    "btbupd "
                    f"cycle={cycle + 1} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"pc=0x{(update_pc or 0):08x} "
                    f"tgt=0x{(_read_int(btb_update_target_sig) or 0):08x} "
                    f"taken={_read_bool(btb_update_taken_sig)} "
                    f"comp={_read_bool(btb_update_compressed_sig)}"
                )
            pc = _read_int(pc_sig)
            if in_trace_window(pc):
                control_flow_debug_events.append(
                    "fetch  "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x5={last_x5_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x11={last_x11_commit} "
                    f"x19={last_x19_commit} "
                    f"fetch_pc=0x{pc:08x} "
                    f"pc_vld={_read_bool(pc_vld_sig)} "
                    f"if_pc=0x{(_read_int(if_pc_live_sig) or 0):08x} "
                    f"if_pc_reg=0x{(_read_int(if_pc_reg_live_sig) or 0):08x} "
                    f"raw=0x{(_read_int(if_raw_parcel_live_sig) or 0):04x} "
                    f"eff=0x{(_read_int(if_effective_instr_sig) or 0):08x} "
                    f"sel_nop={_read_bool(if_sel_nop_live_sig)} "
                    f"sel_comp={_read_bool(if_sel_compressed_sig)} "
                    f"use_buf={_read_bool(if_use_instr_buffer_sig)} "
                    f"prev_lo={_read_bool(if_prev_compressed_lo_sig)} "
                    f"seq_next_pc_reg=0x{(_read_int(pc_seq_next_pc_reg_sig) or 0):08x} "
                    f"next_pc_reg=0x{(_read_int(pc_next_pc_reg_sig) or 0):08x} "
                    f"pred_off={_read_bool(branch_pred_off_sig)} "
                    f"stall={_read_bool(if_stall_sig)} "
                    f"stall_r={_read_bool(if_stall_registered_sig)} "
                    f"dispatch_stall={_read_bool(dispatch_stall_sig)} "
                    f"fe_ser_stall={_read_bool(front_end_cf_serialize_stall_sig)} "
                    f"stall_q={_read_bool(front_end_stall_q_sig)} "
                    f"replay_q={_read_bool(replay_after_dispatch_stall_q_sig)} "
                    f"replay_ser_q={_read_bool(replay_after_serialize_stall_q_sig)} "
                    f"cf_hold={_read_bool(if_control_flow_holdoff_sig)} "
                    f"br_taken={_read_bool(branch_taken_live_sig)} "
                    f"br_target=0x{(_read_int(branch_target_live_sig) or 0):08x} "
                    f"btb_hit={_read_bool(btb_hit_sig)} "
                    f"btb_pred_taken={_read_bool(btb_pred_taken_sig)} "
                    f"pred_used={_read_bool(pred_used_sig)} "
                    f"pred_holdoff={_read_bool(pred_holdoff_sig)} "
                    f"pend_active={_read_bool(pending_prediction_active_sig)} "
                    f"pend_fetch_hold={_read_bool(pending_prediction_fetch_holdoff_sig)} "
                    f"if_ckpt={_read_int(if_ras_ckpt_tos_sig)}/{_read_int(if_ras_ckpt_vc_sig)} "
                    f"pd_ckpt={_read_int(pd_ras_ckpt_tos_sig)}/{_read_int(pd_ras_ckpt_vc_sig)} "
                    f"id_ckpt={_read_int(id_ras_ckpt_tos_sig)}/{_read_int(id_ras_ckpt_vc_sig)} "
                    f"ras_push={_read_bool(ras_is_call_sig)} "
                    f"ras_pop={_read_bool(ras_is_return_sig)} "
                    f"ras_tgt=0x{(_read_int(ras_target_live_sig) or 0):08x} "
                    f"ras_tos={_read_int(ras_tos_sig)} "
                    f"ras_vc={_read_int(ras_valid_count_sig)} "
                    f"ras_pending_pop={_read_bool(ras_pending_pop_sig)} "
                    f"ras_do_push={_read_bool(ras_do_push_sig)} "
                    f"link=0x{(_read_int(ras_link_address_sig) or 0):08x} "
                    f"ras_restore={_read_bool(ras_misprediction_live_sig)} "
                    f"ras_rt_tos={_read_int(ras_restore_tos_live_sig)} "
                    f"ras_rt_vc={_read_int(ras_restore_valid_count_live_sig)} "
                    f"ras_rt_pop={_read_bool(ras_pop_after_restore_live_sig)} "
                    f"commit_v={_read_bool(commit_valid_live_sig)} "
                    f"commit_pc=0x{(_read_int(commit_pc_live_sig) or 0):08x} "
                    f"commit_ret={_read_bool(commit_is_return_live_sig)} "
                    f"commit_call={_read_bool(commit_is_call_live_sig)} "
                    f"commit_ckpt={_read_int(commit_checkpoint_id_live_sig)} "
                    f"commit_has_ckpt={_read_bool(commit_has_checkpoint_live_sig)} "
                    f"commit_pred={_read_bool(commit_predicted_taken_live_sig)} "
                    f"commit_taken={_read_bool(commit_branch_taken_live_sig)} "
                    f"commit_misp={_read_bool(retire_mispredict_sig)} "
                    f"commit_mret={_read_bool(commit_is_mret_live_sig)} "
                    f"trap_pend={_read_bool(trap_pending_live_sig)} "
                    f"trap_pc=0x{(_read_int(rob_trap_pc_live_sig) or 0):08x} "
                    f"trap_cause=0x{(_read_int(rob_trap_cause_live_sig) or 0):08x} "
                    f"trap_taken={_read_bool(trap_taken_live_sig)} "
                    f"mret_start={_read_bool(mret_start_live_sig)} "
                    f"mret_taken={_read_bool(mret_taken_live_sig)} "
                    f"trap_tgt=0x{(_read_int(trap_target_live_sig) or 0):08x} "
                    f"csr_fire={_read_bool(csr_commit_fire_live_sig)} "
                    f"mtvec=0x{(_read_int(csr_mtvec_live_sig) or 0):08x} "
                    f"mepc=0x{(_read_int(csr_mepc_live_sig) or 0):08x} "
                    f"flush={_read_bool(flush_pipeline_live_sig)} "
                    f"commit_flush={_read_bool(commit_is_misprediction_live_sig)} "
                    f"pd_pc=0x{(_read_int(pd_program_counter_live_sig) or 0):08x} "
                    f"pd_instr=0x{(_read_int(pd_final_instruction_live_sig) or 0):08x} "
                    f"id_pc=0x{(_read_int(id_program_counter_live_sig) or 0):08x} "
                    f"id_instr=0x{(_read_int(id_instruction_live_sig) or 0):08x} "
                    f"id_mret={_read_bool(id_is_mret_live_sig)} "
                    f"if_v={_read_bool(if_valid_live_sig)} "
                    f"pd_v={_read_bool(pd_valid_live_sig)} "
                    f"id_v={_read_bool(id_valid_live_sig)} "
                    f"post_flush={_read_int(post_flush_holdoff_live_sig)} "
                    f"csr_in_flight={_read_bool(csr_in_flight_live_sig)} "
                    f"pipe_stall={_read_bool(pipeline_stall_live_sig)} "
                    f"pipe_stall_r={_read_bool(pipeline_stall_registered_live_sig)} "
                    f"rob_full={_read_bool(rob_full_live_sig)} "
                    f"int_full={_read_bool(int_rs_full_live_sig)} "
                    f"mul_full={_read_bool(mul_rs_full_live_sig)} "
                    f"mem_full={_read_bool(mem_rs_full_live_sig)} "
                    f"fp_full={_read_bool(fp_rs_full_live_sig)} "
                    f"lq_full={_read_bool(lq_full_live_sig)} "
                    f"sq_full={_read_bool(sq_full_live_sig)} "
                    f"ckpt_avail={_read_bool(checkpoint_available_sig)} "
                    f"alloc_v={_read_bool(rob_alloc_valid_live_sig)} "
                    f"alloc_pc=0x{(_read_int(rob_alloc_pc_live_sig) or 0):08x} "
                    f"alloc_csr={_read_bool(rob_alloc_is_csr_live_sig)} "
                    f"alloc_mret={_read_bool(rob_alloc_is_mret_live_sig)}"
                )
            if_pc = _read_int(if_pc_sig)
            if in_trace_window(if_pc):
                control_flow_debug_events.append(
                    "ifpd   "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x19={last_x19_commit} "
                    f"if_pc=0x{if_pc:08x} "
                    f"sel_nop={_read_bool(if_sel_nop_sig)} "
                    f"raw=0x{(_read_int(if_raw_parcel_sig) or 0):04x}"
                )
            pd_pc = _read_int(pd_pc_sig)
            if in_trace_window(pd_pc):
                control_flow_debug_events.append(
                    "pdid   "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x19={last_x19_commit} "
                    f"pd_pc=0x{pd_pc:08x} "
                    f"instr=0x{(_read_int(pd_instr_sig) or 0):08x}"
                )
            id_pc = _read_int(id_pc_sig)
            if in_trace_window(id_pc):
                control_flow_debug_events.append(
                    "id     "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x19={last_x19_commit} "
                    f"id_pc=0x{id_pc:08x} "
                    f"op={_read_int(id_op_sig)}"
                )
            issue_pc = _read_int(issue_pc_sig)
            if _read_bool(issue_valid_sig) and in_trace_window(issue_pc):
                control_flow_debug_events.append(
                    "issue  "
                    f"cycle={cycle + 1} "
                    f"x2={last_x2_commit} "
                    f"x8={last_x8_commit} "
                    f"x9={last_x9_commit} "
                    f"x10={last_x10_commit} "
                    f"x19={last_x19_commit} "
                    f"pc=0x{issue_pc:08x} "
                    f"pred_taken={_read_bool(issue_pred_taken_sig)}"
                )
        if progress_interval and (cycle + 1) % progress_interval == 0:
            pc = _read_int(pc_sig)
            pc_vld = _read_bool(pc_vld_sig)
            mem_rd_en = _read_bool(mem_rd_en_sig)
            mem_addr = _read_int(mem_addr_sig)
            mem_wr_en = _read_int(mem_wr_en_sig)
            sq_count = _read_int(sq_count_sig)
            sq_full = _read_bool(sq_full_sig)
            rob_count = _read_int(rob_count_sig)
            dispatch_stall = _read_bool(dispatch_stall_sig)
            branch_pred_off = _read_bool(branch_pred_off_sig)
            lq_issue_mem_found = _read_bool(lq_issue_mem_found_sig)
            lq_sq_check_valid = _read_bool(lq_sq_check_valid_sig)
            lq_sq_can_issue = _read_bool(lq_sq_can_issue_sig)
            lq_sq_do_forward = _read_bool(lq_sq_do_forward_sig)
            lq_cache_hit_fast_path = _read_bool(lq_cache_hit_fast_path_sig)
            lq_mem_outstanding = _read_bool(lq_mem_outstanding_sig)
            cf_debug_suffix = ""
            if coremark_cf_debug_enabled:
                if_pc = _read_int(if_pc_sig)
                pd_pc = _read_int(pd_pc_sig)
                id_pc = _read_int(id_pc_sig)
                if_btb_pred = _read_bool(if_btb_pred_sig)
                pd_btb_pred = _read_bool(pd_btb_pred_sig)
                id_btb_pred = _read_bool(id_btb_pred_sig)
                pd_instr = _read_int(pd_instr_sig)
                id_op = _read_int(id_op_sig)
                cf_debug_suffix = (
                    f" if_pc=0x{(if_pc or 0):08x}"
                    f" pd_pc=0x{(pd_pc or 0):08x}"
                    f" id_pc=0x{(id_pc or 0):08x}"
                    f" if_btb={if_btb_pred}"
                    f" pd_btb={pd_btb_pred}"
                    f" id_btb={id_btb_pred}"
                    f" pd_instr=0x{(pd_instr or 0):08x}"
                    f" id_op={id_op}"
                )
            cocotb.log.info(
                f"Run {run_number} coremark progress: cycle={cycle + 1} "
                f"retired={retired_count} "
                f"delta_retired={retired_count - last_progress_retired} "
                f"mispredicts={retired_mispredicts} "
                f"delta_mispredicts={retired_mispredicts - last_progress_mispredicts} "
                f"pc=0x{(pc or 0):08x} pc_vld={pc_vld} "
                f"mem_rd_en={mem_rd_en} mem_addr=0x{(mem_addr or 0):08x} "
                f"mem_wr_en=0x{(mem_wr_en or 0):x} "
                f"sq_count={sq_count} sq_full={sq_full} "
                f"rob_count={rob_count} dispatch_stall={dispatch_stall} "
                f"head_tag={_read_int(head_tag_live_sig)} "
                f"head_valid={_read_bool(head_valid_live_sig)} "
                f"head_done={_read_bool(head_done_live_sig)} "
                f"head_pc=0x{(_read_int(head_pc_live_sig) or 0):08x} "
                f"head_is_branch={_read_bool(head_is_branch_live_sig)} "
                f"head_is_store={_read_bool(head_is_store_live_sig)} "
                f"head_has_ckpt={_read_bool(head_has_checkpoint_live_sig)} "
                f"issue_v={_read_bool(issue_valid_live_sig)} "
                f"issue_pc=0x{(_read_int(issue_pc_live_sig) or 0):08x} "
                f"ckpt_avail={_read_bool(checkpoint_available_live_sig)} "
                f"branch_pred_off={branch_pred_off} "
                f"lq_issue_mem_found={lq_issue_mem_found} "
                f"lq_sq_check_valid={lq_sq_check_valid} "
                f"lq_sq_can_issue={lq_sq_can_issue} "
                f"lq_sq_do_forward={lq_sq_do_forward} "
                f"lq_cache_hit_fast_path={lq_cache_hit_fast_path} "
                f"lq_mem_outstanding={lq_mem_outstanding}"
                f"{cf_debug_suffix}"
            )
            cocotb.log.info(
                f"Run {run_number} CLINT/serial: cycle={cycle + 1} "
                f"mtime=0x{(_read_u64(_get_signal(dut, 'cpu_and_memory_subsystem.soc.mtime')) or 0):016x} "
                f"mtimecmp=0x{(_read_u64(_get_signal(dut, 'cpu_and_memory_subsystem.soc.mtimecmp')) or 0):016x} "
                f"mtip={_read_bool(_get_signal(dut, 'cpu_and_memory_subsystem.soc.mtip_registered'))} "
                # Sstc: the S-mode timer compare an Sstc kernel or firmware
                # re-arms (opensbi_smoke drives it from its S-mode payload).
                f"stimecmp=0x{(_read_u64(_get_signal(dut, 'cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_file_inst.stimecmp')) or 0):016x} "
                f"priv={_read_int(_get_signal(dut, 'cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_priv'))} "
                f"mstatus=0x{(_read_int(_get_signal(dut, 'cpu_and_memory_subsystem.cpu.hart.cpu_inst.csr_mstatus')) or 0):08x}"
            )
            last_progress_retired = retired_count
            last_progress_mispredicts = retired_mispredicts

        output_length = len(uart_monitor.get_output())
        output_changed = output_length != checked_output_length
        checked_output_length = output_length

        if (
            output_changed
            and success_marker == PASS_MARKER
            and uart_monitor.get_output().count(STORE_STREAM_BANNER) > 1
        ):
            failure_reason = "store-stream benchmark restarted during this boot"
            break

        # An expected console decides the verdict: either marker ends the
        # run, which passes only when its console equals the expected one.
        if (
            expected_lines is not None
            and output_changed
            and (
                uart_monitor.contains(PASS_MARKER) or uart_monitor.contains(FAIL_MARKER)
            )
        ):
            console_diff = console_differences(
                uart_monitor.get_output(), expected_lines
            )
            if console_diff:
                cocotb.log.error(
                    f"Run {run_number} FAILED: console differs from "
                    f"{os.environ['FROST_EXPECTED_CONSOLE']}:\n"
                    + "\n".join(console_diff)
                )
                failure_reason = (
                    f"console differs from {os.environ['FROST_EXPECTED_CONSOLE']}"
                )
            else:
                test_passed = True
            break

        # The failure marker is checked first, so it wins if both appear.
        if output_changed and (
            uart_monitor.contains(FAIL_MARKER)
            or any(uart_monitor.contains(text) for text in uart_failure_texts())
        ):
            cocotb.log.error(f"Run {run_number} FAILED: Program printed failure marker")
            failure_reason = "program printed <<FAIL>> marker"
            break

        if fatal_line is not None:
            # Neither a generic pass nor the announcement proves a hardware stop.
            if output_changed and uart_monitor.contains("<<EXPECT_FATAL>>"):
                expect_fatal = True
            if not expect_fatal:
                continue
            platform = dut.cpu_and_memory_subsystem
            if int(platform.cpu.o_fatal_error.value):
                assert int(platform.cpu.o_fatal_addr.value) == fatal_line
                assert int(platform.soc.memory_errors.axi_wr_errs_q.value) == 1
                # Let registered observations settle, then prove no retirement
                # continues after the retained dirty-line failure.
                await ClockCycles(dut.i_clk, 3)
                for _ in range(20):
                    await RisingEdge(dut.i_clk)
                    assert not int(platform.cpu.o_debug_commit_valid.value)
                cocotb.log.info(
                    f"{app_name}: observed fatal writeback stop at {fatal_line:#x}"
                )
                test_passed = True
                break
            continue

        if not output_changed:
            continue
        if (
            hello_world_period is not None
            and first_greeting_cycle is None
            and uart_monitor.contains(HELLO_WORLD_FIRST_GREETING)
        ):
            first_greeting_cycle = cycle
        if capture_marker and uart_monitor.contains(capture_marker):
            marker_cycle = _native_cycle()
        if has_defined_endpoint:
            # Test suite: look for pass marker
            if success_marker and success_marker_seen(
                uart_monitor.get_output(), success_marker
            ):
                if walk_watch is not None:
                    cocotb.log.info("Run %d: %s", run_number, walk_watch.verify())
                if mret_watch is not None:
                    cocotb.log.info(
                        "Run %d retirement check: %s",
                        run_number,
                        mret_watch.verify(uart_monitor.get_output()),
                    )
                if app_name == "ddr_walk":
                    vcu = os.getenv("FROST_DDR_CAPACITY_LOG2_BYTES") == "31"
                    lines, patterns = (0, 0) if vcu else (4096, 192)
                    output = uart_monitor.get_output()
                    assert re.search(r"DDR_WALK overlap_cycles=[1-9]\d*", output)
                    assert (
                        f"DDR_WALK bytes=262144 zero_lines={lines} patterns={patterns} tags=256 "
                        in output
                    )
                if app_name == "coremark":
                    # Keep the measured loop endpoint at PASS. Include the
                    # final CRLF and reject a failure or other trailing data.
                    for _ in range(COREMARK_CHECK_CYCLES):
                        await clock_edge
                    report = uart_monitor.get_output()
                    if report.count(PASS_MARKER) != 1 or not report.endswith(
                        "\r\n<<PASS>>\r\n"
                    ):
                        failure_reason = "CoreMark missing a unique final <<PASS>> line"
                        break
                    try:
                        parse_coremark_simulation_reports(
                            report,
                            seed_set=os.environ.get("COREMARK_SEED_SET", "performance"),
                        )
                    except ValueError as error:
                        failure_reason = f"CoreMark validation failed: {error}"
                        break
                if app_name == "print_clock_speed":
                    hz = int(
                        os.environ.get("FPGA_CPU_CLK_FREQ", UART_CLK_FREQ_HZ_DEFAULT)
                    )
                    expected_line = f"FPGA Clock Frequency: {hz} Hz\r\n"
                    actual = uart_monitor.get_output().partition(success_marker)[0]
                    assert actual == expected_line, (
                        f"Expected {expected_line!r} before PASS, got {actual!r}"
                    )
                if app_name == "opensbi_smoke":
                    assert "aia-imsic" in uart_monitor.get_output(), (
                        "OpenSBI did not select its IMSIC IPI device"
                    )
                if success_marker == COUNTER_TRAPS_MARKER:
                    from cocotb_tests.counter_traps import verify

                    counts = verify(
                        lambda symbol: _load_symbol_address(symbol, app_name),
                        lambda address, count: read_low_bram_words(dut, address, count),
                    )
                    cocotb.log.info(
                        "Checked %d counter and trap bodies %s",
                        counts.total(),
                        dict(counts),
                    )
                test_passed = True
                break
        else:
            # Open-ended test: look for initial text
            if initial_text and uart_monitor.contains(initial_text):
                for _ in range(UART_DRAIN_CYCLES):
                    await clock_edge
                if uart_monitor.contains(FAIL_MARKER):
                    failure_reason = "program printed <<FAIL>> during the drain"
                    break
                cocotb.log.info(
                    f"Run {run_number}: Found expected text '{initial_text}'"
                )
                test_passed = True
                break

    if test_passed:
        if fatal_line is None and success_marker and app_name != "coremark":
            for _ in range(UART_DRAIN_CYCLES):
                await clock_edge
        output = uart_monitor.get_output()
        # An expected console has already decided the verdict up to the break;
        # reject extra UART text or a late marker emitted during the drain.
        if expected_lines is not None:
            console_diff = console_differences(output.rstrip("\r\n"), expected_lines)
            if console_diff:
                failure_reason = (
                    f"console differs from {os.environ['FROST_EXPECTED_CONSOLE']}"
                )
            else:
                print(output.rstrip("\r\n"), flush=True)
        elif FAIL_MARKER in output:
            failure_reason = "program printed <<FAIL>> marker"
        elif fatal_line is None and success_marker:
            # Some probes label the verdict (for example, MMUREACH <<PASS>>).
            # Only line endings may follow the first marker.
            before, _, after = output.partition(success_marker)
            if (before and not before[-1].isspace()) or after.strip("\r\n"):
                failure_reason = "expected one terminal success marker"

    close_coremark_retire_trace()
    print("\n")  # Newline after UART output
    cocotb.log.info(f"Run {run_number} completed after {cycle + 1} cycles")

    if test_passed and failure_reason is None and fefuzz_activity is not None:
        fefuzz_activity.verify(run_number, uart_monitor.get_output())
    if failure_reason is None and os.environ.get("FROST_EXPECT_PERF_COUNTERS") == "1":
        # Profiling entries (-GPERF_COUNTERS=1) must not pass on zero data:
        # the report's presence line carries the hardware's mperfcount.
        presence = re.search(r"Profiling counters: (\d+)", uart_monitor.get_output())
        if presence is None or int(presence.group(1)) == 0:
            raise AssertionError(
                f"Run {run_number}: FROST_EXPECT_PERF_COUNTERS=1 but the program "
                "did not report present profiling counters"
            )
    if failure_reason is not None:
        if is_coremark_like and coremark_return_events:
            cocotb.log.error(
                "Coremark return trace:\n" + "\n".join(coremark_return_events)
            )
        if is_coremark_like and coremark_retire_trace_path is not None:
            cocotb.log.error(
                "Coremark retire samples captured for "
                + str(coremark_retire_trace_symbol)
                + ": "
                + str(coremark_retire_trace_count)
            )
        if is_coremark_like and coremark_matrix_events:
            cocotb.log.error(
                "Coremark matrix window trace:\n" + "\n".join(coremark_matrix_events)
            )
        if target_pc_events:
            cocotb.log.error("Target PC trace:\n" + "\n".join(target_pc_events))
        if control_flow_trace_label is not None and retired_pc_hist:
            top_retired_pcs = ", ".join(
                f"0x{pc:08x}:{count}" for pc, count in retired_pc_hist.most_common(12)
            )
            cocotb.log.error(
                f"{control_flow_trace_label} retired PC histogram (top 12): "
                + top_retired_pcs
            )
        if control_flow_trace_label is not None and control_flow_debug_events:
            cocotb.log.error(
                f"{control_flow_trace_label} loop trace:\n"
                + "\n".join(control_flow_debug_events)
            )
        if checkpoint_trace_enabled and checkpoint_debug_events:
            cocotb.log.error("Checkpoint trace:\n" + "\n".join(checkpoint_debug_events))
        if app_name == "ras_stress_test" and special_issue_events:
            cocotb.log.error(
                "RAS_stress_test special issue trace:\n"
                + "\n".join(special_issue_events)
            )
        if app_name == "ras_stress_test" and btb_update_events:
            cocotb.log.error(
                "RAS_stress_test BTB update trace:\n" + "\n".join(btb_update_events)
            )
        uart_output = uart_monitor.get_output()
        cocotb.log.error(f"UART output:\n{uart_output}")
        if app_name == "vm_retry_test":
            context = read_low_bram_words(dut, 0x1F000, 14)
            cocotb.log.error(
                "VM cursor, actual/expected PC, cause and tval: %s",
                " ".join(
                    hex(context[i] | context[i + 1] << 32) for i in range(0, 14, 2)
                ),
            )
        case_note = _format_vec_mem_active_case(dut, app_name, uart_output)
        if case_note is not None:
            cocotb.log.error(case_note)
        suffix = f"; {case_note}" if case_note is not None else ""
        raise AssertionError(f"Run {run_number} failed: {failure_reason}{suffix}")

    if not test_passed:
        if is_coremark_like and retired_pc_hist:
            top_retired_pcs = ", ".join(
                f"0x{pc:08x}:{count}" for pc, count in retired_pc_hist.most_common(12)
            )
            cocotb.log.error(
                "Coremark retired PC histogram (top 12): " + top_retired_pcs
            )
        if target_pc_events:
            cocotb.log.error("Target PC trace:\n" + "\n".join(target_pc_events))
        if control_flow_trace_label is not None and retired_pc_hist:
            top_retired_pcs = ", ".join(
                f"0x{pc:08x}:{count}" for pc, count in retired_pc_hist.most_common(12)
            )
            cocotb.log.error(
                f"{control_flow_trace_label} retired PC histogram (top 12): "
                + top_retired_pcs
            )
        if control_flow_trace_label is not None and control_flow_debug_events:
            cocotb.log.error(
                f"{control_flow_trace_label} loop trace:\n"
                + "\n".join(control_flow_debug_events)
            )
        if checkpoint_trace_enabled and checkpoint_debug_events:
            cocotb.log.error("Checkpoint trace:\n" + "\n".join(checkpoint_debug_events))
        if app_name == "ras_stress_test" and special_issue_events:
            cocotb.log.error(
                "RAS_stress_test special issue trace:\n"
                + "\n".join(special_issue_events)
            )
        if app_name == "ras_stress_test":
            if btb_update_events:
                cocotb.log.error(
                    "RAS_stress_test BTB update trace:\n" + "\n".join(btb_update_events)
                )
            cocotb.log.error(
                "RAS_stress_test last architectural commits: "
                f"x8/s0={last_x8_commit} x18/s2={last_x18_commit}"
            )
        uart_output = uart_monitor.get_output()
        cocotb.log.error(f"UART output:\n{uart_output}")
        if on_timeout is not None:
            on_timeout(run_number, max_cycles)
        case_note = _format_vec_mem_active_case(dut, app_name, uart_output)
        if case_note is not None:
            cocotb.log.error(case_note)
        suffix = f"; {case_note}" if case_note is not None else ""
        if fatal_line is not None:
            raise AssertionError(
                f"Run {run_number} failed: expected <<EXPECT_FATAL>> and a fatal "
                f"writeback stop at {fatal_line:#x} within {max_cycles} cycles"
            )
        if has_defined_endpoint:
            raise AssertionError(
                f"Run {run_number} failed: program did not print success marker "
                f"'{success_marker}' within {max_cycles} cycles{suffix}"
            )
        else:
            raise AssertionError(
                f"Run {run_number} failed: program did not print expected text "
                f"'{initial_text}' within {max_cycles} cycles{suffix}"
            )

    if hello_world_period is not None:
        assert first_greeting_cycle is not None, "Missing Hello World greeting 0"
        check_hello_world_period(
            uart_monitor.get_output(), hello_world_period, cycle - first_greeting_cycle
        )

    if coremark_if_check_enabled:
        if coremark_if_check_count == 0:
            raise AssertionError(
                f"Run {run_number}: FROST_COREMARK_IF_CHECK=1 compared no "
                f"instructions of {coremark_if_check_symbol}"
            )
        cocotb.log.info(
            f"Run {run_number}: CoreMark IF check compared "
            f"{coremark_if_check_count} dispatched instructions of "
            f"{coremark_if_check_symbol} with sw.S "
            f"({coremark_if_check_compressed} of them compressed)"
        )
    if irq_precision_check:
        if irq_take_count == 0:
            raise AssertionError(
                f"Run {run_number}: FROST_IRQ_PRECISION_CHECK=1 saw no interrupt taken"
            )
        cocotb.log.info(
            f"Run {run_number}: IRQ precision check saw {irq_take_count} "
            f"interrupt{'' if irq_take_count == 1 else 's'} taken"
        )
    if calibration is not None:
        calibration.finish(uart_monitor.get_output())
    if capture_service is not None:
        capture_service.finish()

    if capture:
        if marker_cycle is None:
            raise AssertionError("native parity requires an observed program marker")
        _write_native_capture(
            Path(capture),
            app_name,
            uart_monitor.cpu_bytes(),
            reset_cycles=reset_cycles,
            program_cycles=cycle + 1,
            marker_cycle=marker_cycle,
            image_sha256=image_sha256,
        )


async def run_uart_echo_interaction(
    dut: Any,
    uart_monitor: UartMonitor,
    uart_driver: UartRxDriver,
    debug_monitor: UartMmioDebugMonitor | None,
    max_cycles: int,
    run_number: int,
) -> None:
    """Run uart_echo by injecting UART RX input and checking echoed response."""
    prompt = "frost> "
    test_line = "xyz"
    expected_echo = f"{prompt}{test_line}"
    expected_response = f'You typed: "{test_line}"'

    try:
        await wait_for_uart_text(
            dut, uart_monitor, prompt, max_cycles=max_cycles, start_index=0
        )
    except AssertionError:
        if debug_monitor:
            debug_monitor.dump_recent()
        raise

    send_idx = len(uart_monitor.get_output())
    if debug_monitor:
        debug_monitor.reset_events(reset_counts=True)
    await uart_driver.send((test_line + "\r").encode("ascii"))

    try:
        await wait_for_uart_text(
            dut, uart_monitor, expected_echo, max_cycles=max_cycles, start_index=0
        )
        await wait_for_uart_text(
            dut,
            uart_monitor,
            expected_response,
            max_cycles=max_cycles,
            start_index=send_idx,
        )
    except AssertionError:
        if debug_monitor:
            debug_monitor.dump_recent()
        raise

    cocotb.log.info(f"Run {run_number}: uart_echo echoed '{test_line}'")


@cocotb.test(skip=os.environ.get("COCOTB_TOPLEVEL") == "cpu_top")
@takes_last_edge
async def test_real_program(dut: Any) -> None:
    """Reset and run the loaded program NUM_RUNS times, checking UART each run."""
    success_marker, initial_text, has_defined_endpoint, app_name = (
        get_expected_behavior()
    )
    if uart_success_texts():
        # A boot lane: the pass condition is console text of the boot stages.
        success_marker = " | ".join(uart_success_texts())
        initial_text, has_defined_endpoint = None, True

    fatal_stop_irq_test = (
        app_name == "memerr_test" and os.environ.get("FROST_TEST_FATAL_STOP_IRQ") == "1"
    )
    fatal_stop_errors: list[str] = []
    irq_count = None
    if fatal_stop_irq_test:
        from cocotb_tests.fatal_stop_irq import IRQ_CASES, check_fatal_stop_irq

        irq_count = len(IRQ_CASES)
    num_runs = real_program_runs(NUM_RUNS, irq_cases=irq_count)

    if app_name == "hello_world" and "FROST_HELLO_WORLD_PERIOD_TICKS" in os.environ:
        initial_text = HELLO_WORLD_SECOND_GREETING

    # Program boots keep the external AXI reset inactive. The behavioral
    # DDR model takes system reset independently of this pin.
    if hasattr(dut, "i_ddr_axi_rst_n"):
        dut.i_ddr_axi_rst_n.value = Immediate(1)
    await prepare_program_start(dut)
    start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
    start_cpu_clock(dut)
    if trace_path := os.environ.get("FROST_MMU_REACH_TRACE"):
        from cocotb_tests.mmu.reach_trace import capture

        cocotb.start_soon(capture(dut, cpu_clock(dut), trace_path))
    if trace_path := os.environ.get("FROST_PTW_COHERENCE_TRACE"):
        from cocotb_tests.mmu.reach_trace import capture_coherence

        cocotb.start_soon(capture_coherence(dut, cpu_clock(dut), trace_path))
    if trace_path := os.environ.get("FROST_VEC_PERF_TRACE"):
        from cocotb_tests.vector.perf_trace import capture as capture_vector_perf

        cocotb.start_soon(capture_vector_perf(dut, cpu_clock(dut), trace_path))
    if trace_path := os.environ.get("FROST_VEC_FP_PROFILE"):
        from cocotb_tests.vector.fp_profile import capture as capture_fp_profile

        cocotb.start_soon(capture_fp_profile(dut, cpu_clock(dut), trace_path))
    # i_clk_div4 exists only in frost.sv, not in the cpu_tb.sv testbench. It is
    # derived from i_clk rather than started as an independent Clock because the
    # dc_fifo clock domain crossing needs a fixed phase relationship.
    if hasattr(dut, "i_clk_div4"):
        cocotb.start_soon(generate_divided_clock(dut))
        # frost.sv always has the NIC's ports. They are driven without a
        # per-port check, so a renamed port fails here instead of silently
        # leaving the MAC unclocked.
        if os.environ.get("FROST_NIC_MAC_CLOCKS", "1") == "0":
            hold_nic_without_mac_clocks(
                dut, (dut.cpu_and_memory_subsystem.soc.nic_access_q,)
            )
        else:
            start_nic_mac_clocks(dut, edges_without_delay=True)

    configure_branch_prediction(dut)

    from cocotb_tests import rva23_common

    profile_watch: rva23_common.Monitor | None = None
    if rva23_common.select_suite(
        app_name, os.getenv("FROST_RVA23_SUITE"), os.getenv("FROST_RVA23_SLICE", "0")
    ):
        from cocotb_tests import rva23_order

        assert app_name is not None
        tier = os.environ.get("FROST_COCOTB_MEM_CONFIG", "bram")
        assert num_runs == {"bram": 2, "ddr": 1}[tier], (
            f"{tier} requested {num_runs} boots"
        )
        rva23_common.check_profile(os.environ["FROST_VERILATOR_EXTRA_ARGS"].split())
        image = rva23_common.Image(program_elf_path(app_name))
        suite_id = rva23_common.SUITES[app_name]
        suite = rva23_common.program(app_name)
        image.check_map(suite_id, int(os.getenv("FROST_RVA23_SLICE", "0")))
        rva23_order.check_boot(image, app_name, tier)
        assert image.pc["u_begin"] == _load_symbol_address("u_begin", app_name)
        suite.audit(image)
        size = rva23_common.total_bytes(suite.LAYOUT)
        if suite_id:
            profile_watch = rva23_order.OrderedMonitor(
                dut, cpu_clock(dut), image, size, read_low_bram_words, suite, tier
            )
        else:
            suite.check_fp()
            profile_watch = rva23_common.Monitor(
                dut, cpu_clock(dut), image, size, read_low_bram_words
            )

    check_priv_state = os.environ.get("FROST_PRIV_STATE") == "1"
    if check_priv_state:
        from cocotb_tests import priv_state

        priv_state.check_profile(app_name, os.environ)

    max_cycles = real_program_cycle_limit(app_name, os.environ)

    cocotb.log.info(f"Running app_name={app_name}, max_cycles={max_cycles}")
    if app_name in MRET_PROGRAMS:
        assert NUM_RUNS > 0, f"{app_name} requires at least one boot"

    # Start UART monitor (runs across every program run)
    uart_monitor = UartMonitor(dut)
    await uart_monitor.start()
    transcript = UART_TRANSCRIPTS.get(app_name or "")
    # A boot lane's SPI flash: the image the runner packed, or the one named.
    flash_image = os.environ.get("FROST_SPI_FLASH_IMAGE") or (
        "spi_flash.bin" if os.environ.get("FROST_SPI_FLASH_STAGES") else None
    )
    if flash_image:
        from cocotb_tests.spi_flash_model import SpiFlashModel

        flash_model = SpiFlashModel.from_file(dut, Path(flash_image))
        flash_model.start()
        # The DDR controller's status as the boot stages read it: calibrated
        # and scrubbed. The port's default of 3 does not reach a cocotb top,
        # whose undriven inputs read 0, and the FSBL waits for both bits.
        if hasattr(dut, "i_ddr_status"):
            dut.i_ddr_status.value = 3
        cocotb.log.info(
            f"SPI flash model: {flash_image}, {len(flash_model.image)} bytes at "
            f"0x{flash_model.base_address:08X}"
        )
    line_monitor = None
    if os.environ.get("FROST_UART_LINE_CHECK") == "1":
        line_monitor = UartLineMonitor(dut)
        await line_monitor.start()
    if transcript is not None or initial_text == HELLO_WORLD_SECOND_GREETING:
        assert line_monitor is not None, "This test requires the UART TX line monitor"

    if app_name == "walk_past_test":
        from cocotb_tests.if_stage.walk_past_watch import watch

        ranges = _load_symbol_ranges(["wp_odd_overlap", "wp_slot2_at_stale"], app_name)
        cocotb.start_soon(
            watch(
                dut,
                cpu_clock(dut),
                ranges["wp_odd_overlap"][0],
                ranges["wp_slot2_at_stale"][1],
            )
        )

    latency_watch = None
    if os.environ.get("FROST_VEC_IRQ_LATENCY") == "1":
        from cocotb_tests.vec_irq_latency import VectorIrqLatency

        latency_watch = VectorIrqLatency(dut, cpu_clock(dut), app_name)
        cocotb.start_soon(latency_watch.run())

    # Optional trap and MRET hang diagnostics.
    if os.environ.get("FROST_WEDGE_MONITOR") == "1":
        cocotb.start_soon(wedge_monitor(dut, uart_monitor))
    if os.environ.get("FROST_HANG_PROBE"):
        from cocotb_tests.hang_probe import hang_probe

        cocotb.start_soon(hang_probe(dut, cpu_clock(dut)))
    cocotb.start_soon(ddr_write_watch(dut))
    cocotb.start_soon(l0_hit_watch(dut))
    cocotb.start_soon(bp_trace(dut))
    cocotb.start_soon(bp_count(dut))

    uart_driver = None
    debug_monitor = None
    if app_name == "uart_echo":
        uart_driver = UartRxDriver(dut)
        debug_monitor = UartMmioDebugMonitor(dut)
        await debug_monitor.start()
    elif app_name == "fs_off_test":
        # fs_off_test checks that a trapping FS=Off FP load leaves a waiting
        # UART RX byte unread; the bench sends it (0x5A) once per run.
        uart_driver = UartRxDriver(dut)
    store_watch = None
    if app_name == "cached_store_burst_test":
        from cocotb_tests.cache.store_burst_watch import StoreBurstWatch

        store_watch = StoreBurstWatch(dut)
        cocotb.start_soon(store_watch.run())
    # full_line_test requires its events; FROST_FULL_LINE_WATCH=1 counts them
    # for any program without requiring any.
    full_line_watch = None
    if app_name == "full_line_test" or os.environ.get("FROST_FULL_LINE_WATCH"):
        from cocotb_tests.cache.full_line_watch import (
            FULL_LINE_TEST_EVENTS,
            FullLineWatch,
        )

        full_line_watch = FullLineWatch(
            dut, FULL_LINE_TEST_EVENTS if app_name == "full_line_test" else ()
        )
        cocotb.start_soon(full_line_watch.run())
    # FROST_CMO_DDR_CHECK=1: the program brackets Zicbom operations with
    # sscratch windows whose DDR write-backs are checked (cache/cmo_ddr_watch).
    cmo_watch = None
    if os.environ.get("FROST_CMO_DDR_CHECK") == "1":
        from cocotb_tests.cache.cmo_ddr_watch import CmoDdrWatch

        assert app_name is not None
        cmo_watch = CmoDdrWatch(dut, app_name)
        cocotb.start_soon(cmo_watch.run_cpu(cpu_clock(dut)))
        cocotb.start_soon(cmo_watch.run())
    # FROST_TAG_CONTROLLER_WATCH=1: count what main memory's capability tags
    # do in each run (cache/tag_controller_watch).
    tag_watch = None
    if os.environ.get("FROST_TAG_CONTROLLER_WATCH") == "1":
        from cocotb_tests.cache.tag_controller_watch import TagControllerWatch

        tag_watch = TagControllerWatch(dut)
        cocotb.start_soon(tag_watch.run())
    # FROST_CAP_DEVICE_WATCH=1: check that capability-width accesses refused on
    # a device page from the S1 cache leave the core alone (mmu/cap_device_watch).
    cap_device_watch = None
    if os.environ.get("FROST_CAP_DEVICE_WATCH") == "1":
        from cocotb_tests.mmu.cap_device_watch import CapDeviceWatch

        cap_device_watch = CapDeviceWatch(dut)
        cocotb.start_soon(cap_device_watch.run())
    nic_peer = NicEchoPeer(dut, uart_monitor) if app_name == "nic_echo" else None
    ecc_driver = EccReportDriver(dut) if app_name == "memerr_test" else None
    if app_name in ("memerr_readback", "ddr_walk"):
        cocotb.start_soon(EccReportDriver(dut).poll())
    coverage = (
        FpuSquashCoverage(dut)
        if app_name == "fpu_assembly_test"
        else DelayedBranchFetchCoverage(dut)
        if app_name == "served_window_resteer"
        else VectorConfigCoverage(dut)
        if app_name == "vec_vsetvl_test"
        else CmoTimerCoverage(dut)
        if app_name == "cbo_mgmt_test"
        else AmoInterruptCoverage(dut, uart_monitor)
        if app_name == "amo_irq_torture"
        else DeferredScCoverage(dut)
        if app_name == "irq_take_hold_test"
        else PointerMaskingInterruptCoverage(dut)
        if app_name == "pm_test"
        else WfiRecoveryWatch(dut)
        if app_name == "wfi_seed_recovery"
        else RasRepairCoverage(dut)
        if app_name == "ras_repair_bench"
        else FastBtbContractCoverage(dut)
        if app_name == "fast_btb_contract_test"
        else OddHalfwordPredictionCoverage(dut)
        if app_name == "odd_halfword_pred_test"
        else None
    )
    if coverage is not None:
        cocotb.start_soon(coverage.run())

    vector_watch = None
    if app_name == "vec_order_test":
        from cocotb_tests.vector.memory_watch import VectorMemoryWatch

        vector_watch = VectorMemoryWatch(dut)
        cocotb.start_soon(vector_watch.run())

    result_watch = None
    if app_name in ("vec_cfg_recovery_test", "vec_crypto_irq_test"):
        from cocotb_tests.vector.config_watch import ConfigWatch
        from cocotb_tests.vector.crypto_irq_watch import CryptoIrqWatch, GrantWatch

        watcher: type[ConfigWatch | CryptoIrqWatch | GrantWatch]
        if app_name == "vec_cfg_recovery_test":
            watcher = ConfigWatch
        elif os.environ.get("FROST_CRYPTO_IRQ_GRANT"):
            watcher = GrantWatch
        else:
            watcher = CryptoIrqWatch
        result_watch = watcher(
            dut, _load_symbol_ranges(list(watcher.GATE_NAMES), app_name)
        )
        cocotb.start_soon(result_watch.run())

    # The architecture-test runner names the low-BRAM bytes that hold the
    # signature once the program passes, as "address:length" in hex, and the
    # file to write them to (tests/test_arch_compliance.py).
    arch_signature = os.environ.get("FROST_ARCH_SIGNATURE")

    result_file = os.environ.get("FROST_GUEST_RESULT_FILE")
    uart_runs: list[str] = []
    completed_runs = 0
    for run_number in range(1, num_runs + 1):
        profile_task = None
        if profile_watch is not None:
            profile_watch.stop = False
            profile_watch.clear()
            if isinstance(profile_watch, rva23_order.OrderedMonitor):
                profile_watch.start(run_number)
            profile_task = cocotb.start_soon(profile_watch.run())
        if tag_watch is not None:
            tag_watch.clear()
        if cap_device_watch is not None:
            cap_device_watch.clear()
        if run_number > 1:
            cocotb.log.info(f"=== Asserting reset for {RESET_CYCLES} cycles ===")
            uart_monitor.clear()
            if line_monitor is not None:
                line_monitor.clear()
            dut.i_rst_n.value = 0
            if hasattr(dut, "i_uart_rx"):
                dut.i_uart_rx.value = 1
            if hasattr(dut, "i_external_interrupt"):
                dut.i_external_interrupt.value = 0
            for _ in range(RESET_CYCLES):
                await RisingEdge(dut.i_clk)
        else:
            dut.i_instr_mem_en.value = 0
            dut.i_rst_n.value = 0
            if hasattr(dut, "i_uart_rx"):
                dut.i_uart_rx.value = 1
            if hasattr(dut, "i_external_interrupt"):
                dut.i_external_interrupt.value = 0
            for _ in range(RESET_CYCLES):
                await RisingEdge(dut.i_clk)
            await wait_for_power_on_reset(dut)
            # Output qualifiers are arbitrary before the first completed reset.
            uart_monitor.clear()
            if line_monitor is not None:
                line_monitor.clear()

        # Reset takes a few cycles to reach the CPU, and the last run goes on
        # until it does. Clear these only now, so they collect nothing from it.
        if coverage is not None:
            coverage.clear()
        if cmo_watch is not None:
            cmo_watch.clear()
        dut.i_rst_n.value = 1
        if run_number == 1 and nic_peer is not None:
            nic_peer.start_collect()
        if run_number == 1 and ecc_driver is not None:
            cocotb.start_soon(ecc_driver.run())

        if run_number == 1 and os.environ.get("FROST_MIDRESET") == "1":
            await _mid_traffic_reset(dut, uart_monitor, line_monitor)
        cocotb.log.info(f"=== Starting run {run_number} of {num_runs} ===")

        access_watch = None
        if app_name in (
            "vec_page_reuse_test",
            "vec_mem_source_eew_test",
            "vec_uncached_grant_test",
        ):
            from cocotb_tests.vector.access_watch import AccessWatch

            access_watch = AccessWatch(
                dut,
                app_name,
                int(os.environ["FROST_ACCESS_VLEN"]),
                lambda name: _load_symbol_address(name, app_name),
            )
            access_task = cocotb.start_soon(access_watch.run())

        if app_name == "uart_echo":
            assert uart_driver is not None
            await run_uart_echo_interaction(
                dut,
                uart_monitor,
                uart_driver,
                debug_monitor,
                max_cycles,
                run_number=run_number,
            )
        elif fatal_stop_irq_test:
            error = await check_fatal_stop_irq(
                dut,
                uart_monitor,
                cpu_clock(dut),
                run_number,
                max_cycles,
                FATAL_WRITEBACK_LINES["memerr_test"],
            )
            if error is not None:
                fatal_stop_errors.append(error)
        else:
            dma_order = None
            if app_name == "dma_torture":
                from cocotb_tests.cache.dma_order import check_dma_order

                dma_order = cocotb.start_soon(check_dma_order(dut))
            if nic_peer is not None:
                nic_peer.start_run()
            if app_name == "fs_off_test":
                assert uart_driver is not None
                cocotb.start_soon(uart_driver.send(b"\x5a"))
            try:
                await run_until_complete(
                    dut,
                    uart_monitor,
                    success_marker,
                    initial_text,
                    has_defined_endpoint,
                    max_cycles,
                    run_number=run_number,
                    app_name=app_name,
                    on_timeout=(
                        coverage.check_wake
                        if isinstance(coverage, WfiRecoveryWatch)
                        else None
                    ),
                )
            finally:
                if profile_watch is not None and profile_task is not None:
                    profile_watch.stop = True
                    try:
                        await profile_task
                    finally:
                        if isinstance(profile_watch, rva23_order.OrderedMonitor):
                            await profile_watch.join()
                    await RisingEdge(dut.i_clk)
            if profile_watch is not None:
                context = f"boot={run_number} slice={os.getenv('FROST_RVA23_SLICE', '0')} seed={os.getenv('FROST_RANDOM_START_SEED')} DDR={os.getenv('FROST_DDR_MODEL_SEED')}"
                try:
                    if isinstance(profile_watch, rva23_order.OrderedMonitor):
                        summary = profile_watch.verify()
                    else:
                        summary = suite.verify(
                            profile_watch.snapshot(), profile_watch.events, image.pc
                        )
                except AssertionError as error:
                    raise AssertionError(f"{context} {error}") from error
                cocotb.log.info("RVA23U64 %s %s", context, summary)
            if app_name == "vec_vsetvl_test":
                from cocotb_tests.rva23_plan import check_grants

                check_grants(uart_monitor.get_output())
            if dma_order is not None:
                assert dma_order.done(), "Missing DMA restart or copy trial"
                await dma_order
            if nic_peer is not None:
                nic_peer.verify()
            if vm_program := os.environ.get("FROST_VM_SIGNATURE"):
                from cocotb_tests import vm_signature

                count = 2 * sum(map(len, vm_signature.expected(vm_program).values()))
                words = read_low_bram_words(dut, vm_signature.BASE, count)
                for summary in vm_signature.check(vm_program, words):
                    print(summary, flush=True)
            if arch_signature is not None:
                address, length = (
                    int(field, 16) for field in arch_signature.split(":")
                )
                words = read_low_bram_words(dut, address, length // 4)
                with open(os.environ["FROST_ARCH_SIGNATURE_FILE"], "a") as signature:
                    signature.write(" ".join(f"{word:08x}" for word in words) + "\n")
        if check_priv_state:
            words = read_low_bram_words(
                dut, priv_state.ADDRESS, priv_state.SIGNATURE_WORDS
            )
            counts = priv_state.check_signature(words)
            cocotb.log.info("Privilege state bodies checked %s", counts)
        if "FROST_ARCH_VECTOR_VLEN" in os.environ:
            from cocotb_tests.vector import arch_signature as vector_signature

            vector_address = _load_symbol_address("vec_arch_signature", app_name)
            assert vector_address is not None, "missing vector profile signature"
            vlen = int(os.environ["FROST_ARCH_VECTOR_VLEN"])
            words = read_low_bram_words(
                dut, vector_address, vector_signature.signature_words(vlen)
            )
            cocotb.log.info(
                "Vector signature: %s", " ".join(f"{word:08x}" for word in words)
            )
            cocotb.log.info(
                vector_signature.verify(
                    words, vlen, perf_counters=os.environ["FROST_EXPECT_MISA_X"] == "1"
                )
            )
        if app_name == "mmu_reach":
            from cocotb_tests.mmu.reach import check_reach

            check_reach(uart_monitor.get_output())
            cocotb.log.info("Checked all 37 MMUREACH timing rows")
        elif app_name == "mispen_probe":
            _check_mispen(uart_monitor.get_output())
        elif app_name == "vec_stream_bench":
            from cocotb_tests.vector.program_results import check_stream

            check_stream(uart_monitor.get_output(), int(os.environ["VLEN"]))
        elif app_name == "vec_string_sweep":
            from cocotb_tests.vector.program_results import check_string_shard

            check_string_shard(
                uart_monitor.get_output(), os.environ["FROST_STRING_SHARD"]
            )
        elif app_name == "vec_util_matrix":
            from vector_pmu import check_output as check_utilization

            rows_checked = check_utilization(
                uart_monitor.get_output(),
                os.environ.get("FROST_VEC_UTIL_PAGE", ""),
                vlen=int(os.environ["VLEN"]),
                fp_lanes=int(os.environ.get("FROST_VECTOR_FP_LANES", "4")),
                mul_lanes=int(os.environ.get("FROST_VEC_MUL_LANES", "8")),
            )
            cocotb.log.info("Checked %d vector utilization rows", rows_checked)
        elif app_name == "vec_perf_bench":
            from vector_perf import check_output

            rows = check_output(uart_monitor.get_output(), int(os.environ["VLEN"]))
            cocotb.log.info("Vector/scalar ratchet checked %d pairs", len(rows))
        elif app_name == "vec_perf_bench_shapes":
            from vector_perf_shapes import check_shapes_output

            rows = check_shapes_output(
                uart_monitor.get_output(), int(os.environ["VLEN"])
            )
            cocotb.log.info("FP software method ratchet checked %d pairs", len(rows))
        if app_name == "opensbi_smoke":
            check_opensbi_dbcn(uart_monitor.get_output())
            if os.environ.get("FROST_EXPECT_MISA_V") == "1":
                assert (
                    "  ok   misaligned vl1re32 preserves vill and zero vl\r\n"
                    in uart_monitor.get_output()
                ), "Vector firmware checks did not complete"
        elif app_name == "call_stress":
            check_call_stress_printf(uart_monitor.get_output())
        if line_monitor is not None:
            await check_uart_line(dut, uart_monitor, line_monitor, transcript)
        if coverage is not None:
            coverage.verify(run_number)
        if store_watch is not None:
            store_watch.verify()
        if full_line_watch is not None:
            full_line_watch.verify(cocotb.log)
        if access_watch is not None:
            access_task.cancel()
            access_watch.probe.verify(uart_monitor.get_output())
        if vector_watch is not None:
            vector_watch.verify()
        if result_watch is not None:
            result_watch.verify()
        if cmo_watch is not None:
            cmo_watch.verify()
        if tag_watch is not None:
            tag_watch.verify(cocotb.log, run_number)
        if cap_device_watch is not None:
            cap_device_watch.verify(cocotb.log, run_number)
        # Serial TX can keep the monitor running beyond the marker drain.
        # Re-check an expected console (which may hold <<FAIL>>) so trailing
        # text or a late marker cannot slip past the earlier check.
        expected_lines = expected_console()
        if expected_lines is not None:
            console_diff = console_differences(
                uart_monitor.get_output().rstrip("\r\n"), expected_lines
            )
            assert not console_diff, (
                f"Run {run_number} failed: console differs from "
                f"{os.environ['FROST_EXPECTED_CONSOLE']}:\n" + "\n".join(console_diff)
            )
            cocotb.log.info(
                f"Run {run_number} PASSED: console equals "
                f"{os.environ['FROST_EXPECTED_CONSOLE']} ({len(expected_lines)} lines)"
            )
        else:
            assert not uart_monitor.contains(FAIL_MARKER), (
                f"Run {run_number} failed: program printed <<FAIL>> marker"
            )
        if result_file:
            uart_runs.append(uart_monitor.get_output())
        completed_runs += 1

    if latency_watch is not None:
        latency_watch.verify()
    uart_monitor.stop()
    if line_monitor is not None:
        line_monitor.stop()
    if debug_monitor:
        debug_monitor.stop()

    assert completed_runs == num_runs, f"Completed {completed_runs}/{num_runs} boots"
    assert not fatal_stop_errors, "\n".join(fatal_stop_errors)
    # Standalone suites consume only this file and a fresh passing XML case.
    if result_file:
        with open(result_file, "x") as stream:
            json.dump({"app": app_name, "runs": uart_runs}, stream)
    if success_marker:
        for run_number in range(1, num_runs + 1):
            cocotb.log.info(f"Run {run_number} PASSED: Program printed success marker")
    cocotb.log.info(f"=== All {num_runs} run(s) completed successfully ===")


if get_expected_behavior()[3] == "uart_echo":
    from cocotb_tests.uart_rx_probe import check_uart_receive

    async def _boot_uart_echo(dut: Any) -> UartRxDriver:
        """Boot a fresh copy of the echo firmware with all other inputs idle."""
        await prepare_program_start(dut)
        configure_branch_prediction(dut)
        driver = UartRxDriver(dut)
        dut.i_external_interrupt.value = 0
        start_clocks((dut.i_clk,), CLK_PERIOD_NS * 1000)
        start_cpu_clock(dut)
        cocotb.start_soon(generate_divided_clock(dut))
        hold_nic_without_mac_clocks(
            dut, (dut.cpu_and_memory_subsystem.soc.nic_access_q,)
        )
        await ClockCycles(dut.i_clk, RESET_CYCLES)
        await wait_for_power_on_reset(dut)
        dut.i_rst_n.value = 1
        return driver

    @cocotb.test()
    @takes_last_edge
    async def uart_rx_valid_frame(dut: Any) -> None:
        """Check one 8N1 frame, one RX interrupt and one RBR read."""
        await check_uart_receive(dut, await _boot_uart_echo(dut), prolonged=False)

    @cocotb.test()
    @takes_last_edge
    async def uart_break_release(dut: Any) -> None:
        """One break delivers one zero with FE and BI and one RX interrupt."""
        await check_uart_receive(dut, await _boot_uart_echo(dut), prolonged=True)


# The standalone tile exposes both fetch IDs. Drive its AXI port so a single
# response can fail or wait independently of the page-table walks.
if os.environ.get("COCOTB_TOPLEVEL") == "cpu_top":
    from cocotb_tests.integration.test_cpu_top import System, addi, csr, store
    from encoders.instruction_encode import enc_b, enc_i, enc_lui, enc_r

    P = 0x40FFE
    Q = P + 2
    P_LINE = 0x12FE0
    Q_LINE = 0x16000
    HANDLER = 0x2000
    DATA = 0x80008000
    MRET = 0x30200073

    def _split_program(
        dut: Any, entry: int, low: int = 0x0293, *, page_fault: bool = False
    ) -> System:
        """Enter S at entry with Sv39 RX code and M traps."""
        s = System(dut)
        # Root, middle and leaf tables in cached DDR. Set A/D in advance.
        s.program([(0x80002 << 10) | 1], 0x80001000)
        s.program([(0x80003 << 10) | 1], 0x80002000)
        s.program([(0x12 << 10) | 0x4B], 0x80003000 + 8 * (P >> 12))
        if page_fault:
            s.program([((DATA >> 12) << 10) | 0xC7], 0x80003000 + 8 * 0x50)
            s.program([store(0, 6, 0, 3)], P_LINE + 26)  # SD at P-4
        else:
            # ADDI t0,zero,1 across two noncontiguous physical pages.
            s.program([(0x16 << 10) | 0x4B], 0x80003000 + 8 * (Q >> 12))
            s.program([0x0010], Q_LINE)
        s.program([low], P_LINE + 30)
        s.program([MRET if page_fault else 0x6F], HANDLER)
        boot = [
            enc_lui(5, HANDLER >> 12),
            csr(0, 5, 0x305),  # mtvec
            csr(0, 0, 0x302),  # medeleg
            addi(5, 0, 1),
            enc_i(63, 5, 1, 5),  # Sv39
            enc_lui(6, 0x80),
            addi(6, 6, 1),  # root PPN
            enc_r(0, 6, 5, 6, 5),
            csr(0, 5, 0x180),
            0x12000073,  # or, satp, sfence.vma
            addi(5, 0, 1),
            enc_i(11, 5, 1, 5),
            csr(0, 5, 0x300),  # MPP=S
            enc_lui(5, (entry + 2048) >> 12),
            addi(5, 5, entry),
            csr(0, 5, 0x341),  # mepc
        ]
        if page_fault:
            # Enable only MTIE and point x6 at the cached store page.
            boot.extend([addi(5, 0, 128), csr(0, 5, 0x304), enc_lui(6, 0x50)])
        s.program([*boot, MRET])
        return s

    def _save(cpu: Any) -> tuple[int, int, int] | None:
        """Sample the values on the CSR write edge."""
        assert not cpu.trap_save_s.value
        if cpu.trap_save_m.value:
            return (
                int(cpu.trap_cause_internal.value),
                int(cpu.trap_pc_internal.value),
                int(cpu.trap_value_internal.value),
            )
        return None

    async def _early_error(dut: Any, *, branch: bool) -> None:
        """Return Q's SLVERR before P's OKAY and follow the owed fault."""
        entry = P - 0x7FE if branch else P
        s = _split_program(dut, entry)
        if branch:
            s.program([enc_b(0, 0, 0, P - entry)], 0x12800)
        s.read_latency[P_LINE] = 80
        s.error_reads.add(Q_LINE)
        await s.reset()
        await s.start_with_memory()
        dut.i_disable_branch_prediction.value = 1
        cpu = dut.hart.cpu_inst
        front = cpu.if_stage_inst
        pc = front.pc_controller_inst
        fp = dut.hart.uncached_fetch
        reads: list[tuple[int, int]] = []
        pending_slots: set[int] = set()
        responses: list[tuple[int, int]] = []
        redirected = False
        accepted = 0
        saved = False
        if branch:
            # Disable both direction predictors so random-start table entries
            # cannot steer the forward branch in PD before execute recovery.
            front.dir_taken_f0.value = Force(0)
            front.f1_tage_cov.value = Force(0)
        try:
            for _ in range(2000):
                await s.step()
                if pc.i_branch_taken.value and int(pc.i_branch_target.value) == P:
                    if branch and not redirected:
                        front.dir_taken_f0.value = Release()
                        front.f1_tage_cov.value = Release()
                    redirected = True
                # Count reads up to the fault save. A speculative request can
                # reach AXI after the hart has already selected the handler.
                if (
                    not saved
                    and s.accepted_read
                    and s.accepted_read[0] in (P_LINE, Q_LINE)
                ):
                    # The fabric encodes the provider slot in bit 0 of IDs 34/35.
                    slot = s.accepted_read[1] & 1
                    assert slot not in pending_slots
                    pending_slots.add(slot)
                    reads.append(s.accepted_read)
                    s.error_reads.discard(s.accepted_read[0])
                    cocotb.log.info("c%d AR %#x ID %d", s.cycle, *s.accepted_read)
                if reads and not saved:
                    assert not (
                        fp.i_retarget.value
                        or fp.i_invalidate.value
                        or front.any_redirect.value
                    )
                    if (
                        fp.i_line_resp_valid.value
                        and (slot := int(fp.i_line_resp_id.value)) in pending_slots
                    ):
                        pending_slots.remove(slot)
                        responses.append((slot, int(fp.i_line_resp_error.value)))
                        cocotb.log.info(
                            "c%d provider ID %d error=%d", s.cycle, *responses[-1]
                        )
                        if len(responses) == 2:
                            assert (
                                int(fp.slot_valid_q.value)
                                & int(fp.slot_error_q.value)
                                & 1
                            ), "Q error missing before P response"
                    if int(fp.i_pc.value) == P and front.f1_push_valid.value:
                        assert (
                            int(cpu.csr_priv.value) == 1
                            and cpu.csr_fetch_translation_active.value
                        )
                        assert reads == [(P_LINE, 35), (Q_LINE, 34)], reads
                        assert responses == [(0, 1), (1, 0)], responses
                        assert redirected == branch
                        assert (
                            front.f1_collapsed_accept.value and int(fp.ask_q.value) == P
                        )
                        assert int(fp.o_instr.value) >> 16 & 0xFFFF == 0x0293
                        assert bool(front.f1_short_win.value) != branch
                        assert int(front.f1_push_count.value) == (3 if branch else 1)
                        assert bool(fp.ask_need_word1_q.value) == branch
                        if branch:
                            assert (
                                fp.o_instr_word1_ready.value
                                and fp.o_served_fault1.value
                            )
                        accepted = s.cycle
                        cocotb.log.info(
                            "c%d P collapsed short=%d push=%d",
                            accepted,
                            int(front.f1_short_win.value),
                            int(front.f1_push_count.value),
                        )
                    if accepted and not branch:
                        if s.cycle == accepted + 1:
                            assert int(fp.i_pc.value) == Q and int(fp.ask_q.value) == P
                            assert fp.ask_load.value and not fp.i_pa_valid.value, (
                                "missed Q translation gap"
                            )
                            assert (
                                int(fp.slot_valid_q.value)
                                & int(fp.slot_error_q.value)
                                & 1
                            )
                            cocotb.log.info(
                                "c%d Q reload PA invalid owned=%d valid=%d error=%d",
                                s.cycle,
                                int(fp.slot_error_owned.value),
                                int(fp.slot_valid_q.value),
                                int(fp.slot_error_q.value),
                            )
                        if s.cycle == accepted + 2:
                            assert (
                                int(fp.slot_valid_q.value)
                                & int(fp.slot_error_q.value)
                                & 1
                            ), "Q error lost on reload without a valid PA"
                            cocotb.log.info(
                                "c%d Q slot valid=%d",
                                s.cycle,
                                int(fp.slot_valid_q.value),
                            )

                if trap := _save(cpu):
                    assert accepted and not saved and trap == (1, P, Q), trap
                    assert len(reads) == 2, reads
                    saved = True
                    cocotb.log.info(
                        "c%d save cause=%d epc=%#x tval=%#x", s.cycle, *trap
                    )
                retired = s.committed_pcs()
                assert P not in retired
                if HANDLER in retired:
                    assert saved and len(reads) == 2
                    return
        finally:
            if branch and not redirected:
                front.dir_taken_f0.value = Release()
                front.f1_tage_cov.value = Release()
        raise AssertionError(
            f"split fetch timed out: {reads=} {responses=} {accepted=} {saved=}"
        )

    @cocotb.test()
    async def split_fetch_error(dut: Any) -> None:
        """Require one access fault after a short collapsed MRET window."""
        await _early_error(dut, branch=False)

    @cocotb.test()
    async def split_fetch_branch_error(dut: Any) -> None:
        """Require one access fault when branch recovery requests both words."""
        await _early_error(dut, branch=True)

    @cocotb.test()
    async def split_fetch_interrupt(dut: Any) -> None:
        """Compare an armed timer with a pending page fault at the same drain edge."""
        timer = (MCAUSE_INTERRUPT_BIT | 7, P, 0)
        fault = (12, P, Q)
        control = None
        for low in (0x0013, 0x202F):
            s = _split_program(dut, P - 4, low, page_fault=True)
            s.read_latency[DATA] = 32
            await s.reset()
            await s.start_with_memory()
            dut.i_disable_branch_prediction.value = 1
            cpu = dut.hart.cpu_inst
            t = cpu.trap_unit_inst
            pd = _PackedStruct(cpu.from_pd_to_id, PD_TO_ID_FIELDS, "from_pd_to_id")
            packet = _PackedStruct(
                cpu.decoded_packet, ID_TO_EX_FIELDS, "decoded_packet"
            )
            saw_low = False
            decoded_amo = None
            pending = armed = refill = 0
            store_retired = took_timer = returned = False
            for _ in range(1500):
                await s.step()
                assert not cpu.u_tomasulo.u_lq.amo_launch.value
                assert not (
                    cpu.coherent_atomic_active.value or cpu.amo_mem_write_en.value
                )
                retired = s.committed_pcs()
                assert P not in retired
                store_retired |= P - 4 in retired
                returned |= took_timer and bool(cpu.mret_taken.value)
                # Check the fetched halfword before ID substitutes a NOP.
                raw = int(pd.handle.value)
                if not pd.field(raw, "inject_nop") and pd.field(raw, "fetch_fault"):
                    assert pd.field(raw, "program_counter") == P
                    assert pd.field(raw, "fetch_fault_hi")
                    assert pd.field(raw, "instruction") & 0xFFFF == low
                    saw_low = True
                v = int(packet.handle.value)
                if packet.field(v, "is_real") and packet.field(v, "is_fetch_fault"):
                    assert saw_low
                    assert packet.field(v, "program_counter") == P
                    assert packet.field(v, "is_fetch_fault_page")
                    decoded_amo = packet.field(v, "is_amo_instruction")
                    assert not decoded_amo
                    cocotb.log.info(
                        "c%d low=%#06x fault decode AMO=%d", s.cycle, low, decoded_amo
                    )
                if t.exception_pending.value and not pending:
                    assert store_retired and decoded_amo is not None
                    assert (
                        int(cpu.csr_priv.value) == 1
                        and cpu.csr_fetch_translation_active.value
                    )
                    assert int(cpu.csr_mie.value) == 1 << 7
                    assert not (int(cpu.csr_medeleg.value) & (1 << 12))
                    assert not (t.i_sq_committed_empty.value or t.m_take_armed_q.value)
                    pending = s.cycle
                    dut.i_interrupts.value = 2  # MTIP
                if t.m_take_armed_q.value and not armed:
                    assert pending and not t.i_sq_committed_empty.value
                    armed = s.cycle
                if s.accepted_read and s.accepted_read[0] == DATA:
                    # The store miss cannot drain until its line comes back.
                    assert armed and not t.i_sq_committed_empty.value
                    refill = s.cycle

                trap = _save(cpu)
                if pending and not took_timer:
                    assert t.exception_pending.value and cpu.head_valid.value
                    assert int(cpu.rob_trap_pc.value) == P
                    assert (
                        int(t.exception_cause_q.value),
                        int(t.exception_pc_q.value),
                        int(t.exception_tval_q.value),
                    ) == fault
                    if t.i_sq_committed_empty.value:
                        assert (
                            trap
                            and refill
                            and t.m_take_armed_q.value
                            and t.m_int_eligible.value
                        )
                        assert not (
                            t.i_device_read_at_head.value
                            or t.i_csr_irq_update.value
                            or t.i_pipeline_stall.value
                            or cpu.ma_shield.value
                            or cpu.vec_head_shield.value
                        )
                        # No Device transaction or other source of deferral.
                        assert all(tx[4] != 0 for tx in s.transactions)
                        timing = (pending, armed, refill, s.cycle)
                        shield = (
                            decoded_amo,
                            int(cpu.rob_head_is_amo.value),
                            int(cpu.amo_at_head_shield_q.value),
                            int(cpu.trap_amo_shield.value),
                        )
                        cocotb.log.info(
                            "low=%#06x pending/armed/refill/drained=%s AMO decode/head/registered/shield=%s",
                            low,
                            timing,
                            shield,
                        )
                        assert shield == (0, 0, 0, 0)
                        if low == 0x0013:
                            control = timing
                        else:
                            assert timing == control
                if trap:
                    cocotb.log.info(
                        "c%d save cause=%#x epc=%#x tval=%#x", s.cycle, *trap
                    )
                    assert pending and t.i_sq_committed_empty.value
                    await s.step()
                    assert P not in s.committed_pcs()
                    csrs = cpu.csr_file_inst
                    assert (
                        int(csrs.mcause.value),
                        int(csrs.mepc.value),
                        int(csrs.mtval.value),
                    ) == trap
                    dut.i_interrupts.value = 0
                    if took_timer:
                        assert returned and trap == fault
                        break
                    assert trap == timer
                    took_timer = True
                    saw_low = False
            else:
                raise AssertionError(
                    f"split fetch timeout {low=:#x} {pending=} {armed=} {refill=}"
                )

    async def _compressed_window(dut: Any, trap: int, *, second: bool) -> None:
        """Check IF delivery and the committed stream through the two handler stores."""
        s = System(dut)
        window = s.boot + 32
        first_pair = (1, trap) if second else (trap, 1)
        epc = window + 2 * second
        expected = (3, epc, epc) if trap == 0x9002 else (2, epc, 0)
        s.program(
            [
                enc_lui(5, HANDLER >> 12),
                csr(0, 5, 0x305),
                enc_lui(6, 0x40000),
                addi(1, 0, 17),
                addi(2, 0, 23),
                0x13,
                0x13,
                0x13,
            ]
        )
        # Drain the boot stream first. Pad with C.NOP so the following window
        # cannot set the slot-1 hold while the initial trap reaches ID.
        s.read_latency[window] = 64
        s.program(
            [first_pair[0] | first_pair[1] << 16, 0x01050085] + [0x00010001] * 6, window
        )
        s.program([store(1, 6, 0x18, 3), store(2, 6, 0x20, 3), 0x6F], HANDLER)
        await s.reset()
        dut.i_disable_branch_prediction.value = 1
        cpu = dut.hart.cpu_inst
        front = cpu.if_stage_inst
        one = _PackedStruct(cpu.from_if_to_pd, IF_TO_PD_FIELDS, "IF slot 1")
        two = _PackedStruct(cpu.from_if_to_pd_2, IF_TO_PD_FIELDS, "IF slot 2")
        pd2 = _PackedStruct(cpu.from_pd_to_id_2, PD_TO_ID_FIELDS, "PD slot 2")
        start = flushed = handler = 0
        saved = False
        paused = (1, 1, 1, 0, 0)
        retired: list[int] = []
        for _ in range(2000):
            await s.step()
            a, b = int(one.handle.value), int(two.handle.value)
            nops = one.field(a, "sel_nop"), two.field(b, "sel_nop")
            if not nops[0] and one.field(a, "program_counter") == window:
                assert not start and not cpu.dbg_pipeline_stall.value
                assert not (front.any_redirect.value or cpu.fetch_trap_hold_q.value)
                assert not front.q_count_ge.value and int(front.q_avail.value) == 4
                assert int(front.q_pop_count.value) == 2 and not nops[1]
                assert two.field(b, "program_counter") == window + 2
                assert (
                    one.field(a, "raw_parcel"),
                    two.field(b, "raw_parcel"),
                ) == first_pair
                start = s.cycle
                cocotb.log.info("c%d IF pair %04x %04x", start, *first_pair)
            if start and 1 <= s.cycle - start <= 3:
                status = (
                    int(cpu.fetch_trap_hold_q.value),
                    *nops,
                    int(front.q_pop_count.value),
                    int(front.f0_launch.value),
                )
                id2 = bool(cpu.id_slot2_uncond_trap.value)
                cocotb.log.info(
                    "c%d hold/nops/pop/launch=%s ID2 trap=%d", s.cycle, status, id2
                )
                if s.cycle == start + 1:
                    assert not (
                        cpu.dbg_pipeline_stall.value or front.any_redirect.value
                    )
                    assert int(front.q_count_ge.value) == 0b0011  # two parcels left
                    assert (one.field(a, "raw_parcel"), two.field(b, "raw_parcel")) == (
                        0x0085,
                        0x0105,
                    )
                    pd = int(pd2.handle.value)
                    assert bool(pd2.field(pd, "inject_nop")) != second
                    if second:
                        assert pd2.field(pd, "raw_parcel") == trap
                        assert pd2.field(pd, "program_counter") == epc
                    assert status == ((0, 0, 0, 2, 1) if second else paused)
                elif s.cycle == start + 2:
                    assert id2 == second and cpu.id_trap_hold_valid.value
                    assert not cpu.if_s1_trap_hold_set.value
                    # Slot 2 is first recognized in ID. This second pair is
                    # already draining before the registered hold takes effect.
                    assert status == ((0, 0, 0, 2, 1) if second else paused)
                else:
                    assert status == paused
            if trap_save := _save(cpu):
                assert start and not saved and trap_save == expected
                saved = True
                cocotb.log.info(
                    "c%d save cause=%d epc=%#x tval=%#x", s.cycle, *trap_save
                )
            if saved and front.pqueue_flush.value and not flushed:
                flushed = s.cycle
            if flushed and s.cycle == flushed + 1:
                assert not front.q_count_ge.value
            for pc in s.committed_pcs():
                if pc == HANDLER:
                    assert flushed and not handler
                    handler = s.cycle
                retired.append(pc)
            if HANDLER + 4 in retired:
                assert handler and handler - start <= 1024
                assert retired == [
                    *range(s.boot, window, 4),
                    *([window] if second else []),
                    HANDLER,
                    HANDLER + 4,
                ], retired
                assert [(addr, value) for _, addr, value in s.effects] == [
                    (s.device_base + 0x18, 17),
                    (s.device_base + 0x20, 23),
                ]
                cocotb.log.info(
                    "queue flush c%d handler c%d stores=%s", flushed, handler, s.effects
                )
                return
        raise AssertionError(
            f"compressed trap timeout {start=} {saved=} {handler=} {retired=}"
        )

    @cocotb.test()
    @cocotb.parametrize(trap=[0x9002, 0])
    async def slot1_rvc_trap_stops_next_drain(dut: Any, trap: int) -> None:
        """Check that PD suppresses slot 2 and IF pauses after a slot-1 trap."""
        await _compressed_window(dut, trap, second=False)

    # cpu_ooo checks slot 1 at acceptance, so a slot-2 trap waits for ID.
    @cocotb.test()
    @cocotb.parametrize(trap=[0x9002, 0])
    async def slot2_rvc_trap_pauses_after_id(dut: Any, trap: int) -> None:
        """Check both younger drains, the ID hold and precise slot-2 trap retirement."""
        await _compressed_window(dut, trap, second=True)
