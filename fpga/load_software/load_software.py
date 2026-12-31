#!/usr/bin/env python3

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

"""Build an application and load its low-BRAM and optional DDR images over JTAG."""

import argparse
from collections.abc import Mapping
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent.parent

sys.path.insert(0, str(SCRIPT_DIR.parent / "common"))
sys.path.insert(0, str(PROJECT_ROOT / "sw" / "common"))
sys.path.insert(0, str(PROJECT_ROOT / "sw" / "apps"))
sys.path.insert(0, str(PROJECT_ROOT / "linux"))
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "linux/buildroot-external/board/frost"))
from frost_boot_image import (  # noqa: E402
    VCU118_CLK_HZ,
    VCU118_VECTOR_CLK_HZ,
    X3_CLK_HZ,
    read_prebuilt_dtb,
    validate_platform_dtb,
)
from ddr_layout import ddr_data_bytes  # noqa: E402
from debian_kernel import kernel_image  # noqa: E402
from hw_defaults import CPU_ECC_READER_BOARDS  # noqa: E402
from hw_target import add_target_args, select_target, validate_target_args  # noqa: E402
from zvvm import (  # noqa: E402
    SWITCHES as MATRIX_SWITCHES,
    ZVVM_STATE_APPS,
    Profile as MatrixProfile,
    recorded_switches,
)
from vcu118_metadata import (  # noqa: E402
    DEFAULT_RVY,
    VCU118_CPU_CLOCK_HZ_CHOICES,
    VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ,
    VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES,
    VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ,
    VCU118_DEFAULT_VECTOR_VLEN,
    Vcu118Target,
    read_vcu118_bitstream_metadata,
)
from riscv_toolchain import default_riscv_prefix  # noqa: E402
from software_registry import (  # noqa: E402
    COREMARK_PRO_APP_NAMES,
    app_build_directory_name,
    coremark_pro_hardware_error,
    coremark_pro_make_vars,
    is_coremark_pro_program,
)
from sw.apps.coremark_report import CRCS  # noqa: E402

# Applications accepted by the JTAG loader.
VALID_APPS = [
    "bootrom",
    "amo_irq_torture",
    "asid_test",
    "bpred_probe",
    "bpred_trap_pair_test",
    "branch_pred_test",
    "c_ext_test",
    "cbo_mgmt_test",
    "call_stress",
    "cf_ext_test",
    "coremark",
    *COREMARK_PRO_APP_NAMES,
    "csr_test",
    "imsic_csr_test",
    "imsic_msi_test",
    "imsic_aplic_coexist_test",
    "debug_target",
    "ddr_exec_test",
    "ddr_atomic_test",
    "ddr_bench",
    "copy_pair",
    "dram_timing",
    "ddr_heap_test",
    "ddr_smc_test",
    "ddr_test",
    "ddr_walk",
    "dma_torture",
    "fencei_jit_bench",
    "fplat_probe",
    "freertos_demo",
    "fpu_assembly_test",
    "fpu_test",
    "full_line_test",
    "hello_world",
    "irq_take_hold_test",
    "isa_test",
    "itlb_test",
    "l1i_set_test",
    "l2_capacity_chase",
    "linux_irq_active_ddr_test",
    "linux_boot",
    "linux_irq_ddr_test",
    "linux_irq_stack_slot_test",
    "lq_stale_slot_probe",
    "memerr_readback",
    "x3_ue_each_ddr_read",
    "memory_test",
    "misaligned_test",
    "mispen_probe",
    "nic_bench",
    "nic_cmo_loopback",
    "nic_echo",
    "nic_loopback",
    "odd_halfword_pred_test",
    "opensbi_smoke",
    "packet_parser",
    "pd_itt_slot2",
    "pde_return_hazard",
    "perf_off_test",
    "pma_fault_test",
    "print_clock_speed",
    "ptw_coherence_test",
    "ras_stress_test",
    "ras_test",
    "smc_predict_test",
    "smode_test",
    "spanning_test",
    "sprintf_test",
    "sscofpmf_test",
    "store_fill_bench",
    "strings_test",
    "sum_toggle_test",
    "svpbmt_cmo_test",
    "sysreset_test",
    "tick_torture",
    "tomasulo_perf",
    "tomasulo_test",
    "uart_echo",
    "umode_test",
    "vec_arith_test",
    "vec_bf16_test",
    "vec_crypto_exec_test",
    "vec_dot4_q4_bench",
    "vec_ff_test",
    "vec_fp_test",
    "vec_index_test",
    "vec_integer_test",
    "vec_matrix_test",
    "vec_mem_reserved_forms_test",
    "vec_mem_source_eew_test",
    "vec_mem_test",
    "vec_order_test",
    "vec_segment_test",
    "vec_source_eew_test",
    "vec_state_test",
    "vec_stride_test",
    "vec_tile_lsu_test",
    "vec_vsetvl_test",
    "vec_vstart_reload_test",
    "vec_vtype_handoff_test",
    "vm_test",
    "x3_ecc_capture_order",
]

SUPPORTED_VECTOR_VLENS = (128, 256, 512)
SUPPORTED_VEC_STATE_VLENS = (0, *SUPPORTED_VECTOR_VLENS)

# Applications that require a hardware vector unit (every vec_* app except
# vec_state_test, which also checks scalar cores with VEC_VLEN=0).
VECTOR_UNIT_APPS = frozenset(
    app for app in VALID_APPS if app.startswith("vec_") and app != "vec_state_test"
)

# Vector-unit applications that load on X3 only, not on a VCU118 vector build.
# The board loader qualifies vec_bf16_test on X3. Its register images
# cover VLEN 256 and 512 in simulation. VCU118 can also select 128.
X3_ONLY_VECTOR_APPS = frozenset({"vec_bf16_test"})

# Applications compiled with -DVEC_VLEN=<bits> to match the target vector
# width. vec_state_test also accepts 0 (scalar core) and -DVEC_ADVERTISE=<0|1>
# for expected misa.V.
VEC_VLEN_APPS = frozenset(
    {
        "vec_arith_test",
        "vec_crypto_exec_test",
        "vec_dot4_q4_bench",
        "vec_ff_test",
        "vec_fp_test",
        "vec_index_test",
        "vec_stride_test",
        "vec_integer_test",
        "vec_matrix_test",
        "vec_mem_reserved_forms_test",
        "vec_source_eew_test",
        "vec_state_test",
        "vec_tile_lsu_test",
        "vec_vsetvl_test",
        "vec_vstart_reload_test",
        "vec_vtype_handoff_test",
    }
)
VEC_ADVERTISE_APPS = frozenset({"vec_state_test"})
# Programs whose checks follow the matrix switches: vtype readback and
# reserved-word probes. Board builds pass them the switches of the image, as
# simulation does, from the one list in fpga/common/zvvm.py. opensbi_smoke
# takes the same switches from the environment of its Linux build instead.
MATRIX_APPS = ZVVM_STATE_APPS - {"opensbi_smoke"}

MATRIX_TEST_APPS = frozenset({"vec_matrix_test", "vec_tile_lsu_test"})


def enabled_matrix_tests(profile: MatrixProfile) -> set[str]:
    """Select the self-checks that can execute on this image."""
    stages = set()
    if profile.tile:
        stages.add("vec_tile_lsu_test")
    if profile.integer or profile.bf16:
        stages.add("vec_matrix_test")
    return stages


# The vector-only test programs require the X3's vector unit; vec_state_test
# runs on both scalar and vector boards with each board's vector configuration.
BOARD_SPECIFIC_APPS = {
    "bootrom": frozenset({"vcu118"}),
    "memerr_readback": CPU_ECC_READER_BOARDS,
    "x3_ecc_capture_order": CPU_ECC_READER_BOARDS,
    "nic_bench": frozenset({"vcu118"}),
    "vec_arith_test": frozenset({"x3"}),
    "vec_bf16_test": frozenset({"x3"}),
    "vec_crypto_exec_test": frozenset({"x3"}),
    "vec_dot4_q4_bench": frozenset({"x3"}),
    "vec_ff_test": frozenset({"x3"}),
    "vec_fp_test": frozenset({"x3"}),
    "vec_index_test": frozenset({"x3"}),
    "vec_integer_test": frozenset({"x3"}),
    "vec_matrix_test": frozenset({"x3"}),
    "vec_mem_reserved_forms_test": frozenset({"x3"}),
    "vec_mem_source_eew_test": frozenset({"x3"}),
    "vec_mem_test": frozenset({"x3"}),
    "vec_order_test": frozenset({"x3"}),
    "vec_segment_test": frozenset({"x3"}),
    "vec_source_eew_test": frozenset({"x3"}),
    "vec_stride_test": frozenset({"x3"}),
    "vec_tile_lsu_test": frozenset({"x3"}),
    "vec_vsetvl_test": frozenset({"x3"}),
    "vec_vstart_reload_test": frozenset({"x3"}),
    "vec_vtype_handoff_test": frozenset({"x3"}),
    "x3_ue_each_ddr_read": frozenset({"x3"}),
}

# Clock frequency in Hz and default CoreMark iteration counts.
BOARD_CONFIG = {
    # ``has_ddr``: the bitstream provides the JTAG DDR-load master and the
    # cached DDR region. A BRAM-only board sets it False and loads no DDR image.
    "x3": {
        "clock_freq": X3_CLK_HZ,
        "coremark_iterations": 20000,
        "has_ddr": True,
        "l1i_cache_bytes": 64 * 1024,
        "l2_cache_bytes": 2 * 1024 * 1024,
    },
    "vcu118": {
        "clock_freq": VCU118_CLK_HZ,
        "coremark_iterations": 14000,
        "has_ddr": True,
        "l1i_cache_bytes": 32 * 1024,
        "l2_cache_bytes": 4 * 1024 * 1024,
    },
}

# The VCU118 vector build (build.py's RVY default, or vcu118 --vector).
VCU118_VECTOR_CLOCK_FREQ = VCU118_VECTOR_CLK_HZ

# A divided-clock bitstream (build.py --cpu-clock-div) runs the CPU below the
# board's rated clock. FROST_CPU_CLK_HZ gives that clock so the application
# build (FPGA_CPU_CLK_FREQ: UART divisor, timer constants, the Linux device
# tree) matches the programmed bitstream. A scalar VCU118 bitstream built
# with build.py --cpu-clock-hz runs at one of that option's clocks (the same
# list); the vector build's clock is VCU118_VECTOR_CLOCK_FREQ, or with RVY one
# of VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES.
CPU_CLK_ENV = "FROST_CPU_CLK_HZ"
DEBUG_UNSUPPORTED = {
    "linux_boot": "Linux kernel debugging is not available in this extension.",
    "opensbi_smoke": "Debugging OpenSBI and its separate payload is not available in this extension.",
}
DEBUG_APPS = frozenset(VALID_APPS).difference(DEBUG_UNSUPPORTED)
# These applications' Makefiles force MEM_CONFIG=ddr even when the caller asks
# for BRAM, so the build-configuration check expects DDR for them.
FORCED_DDR_APPS = frozenset(
    {
        "amo_irq_torture",
        "linux_irq_active_ddr_test",
        "linux_irq_ddr_test",
        "linux_irq_stack_slot_test",
        "pde_return_hazard",
        "tick_torture",
    }
)


def valid_apps_for_board(board: str, *, vector: bool = False) -> list[str]:
    """Return JTAG applications supported by the selected board."""
    if board not in BOARD_CONFIG:
        raise ValueError(f"Unknown board: {board}")
    return [
        app
        for app in VALID_APPS
        if app not in BOARD_SPECIFIC_APPS
        or board in BOARD_SPECIFIC_APPS[app]
        or (
            board == "vcu118"
            and vector
            and app in VECTOR_UNIT_APPS
            and app not in X3_ONLY_VECTOR_APPS
        )
    ]


def board_clock_freq(
    board: str,
    environment: Mapping[str, str] = os.environ,
    *,
    vector: bool = False,
    recorded: int | None = None,
    rvy_hybrid: bool = False,
    rvy: bool | None = None,
) -> tuple[int, bool]:
    """Return the board's CPU clock in Hz and whether FROST_CPU_CLK_HZ set it.

    ``recorded`` is the clock in the bitstream's metadata, when that is known:
    it is the design's, and a different FROST_CPU_CLK_HZ is refused.
    ``rvy_hybrid`` selects build.py's default clock for that design.
    ``rvy`` False says the design has no capabilities, so that a VCU118 vector
    build has its one clock; None leaves that open, as for a design without a
    record.
    """
    vcu118_vector = board == "vcu118" and bool(vector)
    if recorded:
        rated = recorded
    elif rvy_hybrid and board == "vcu118":
        rated = (
            VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ
            if vcu118_vector
            else VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ
        )
    else:
        rated = (
            VCU118_VECTOR_CLOCK_FREQ
            if vcu118_vector
            else int(BOARD_CONFIG[board]["clock_freq"])
        )
    raw = environment.get(CPU_CLK_ENV, "").strip()
    if not raw:
        return rated, False
    try:
        override = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{CPU_CLK_ENV} must be an integer Hz value, got {raw!r}"
        ) from exc
    if override <= 0:
        raise ValueError(f"{CPU_CLK_ENV} must be positive, got {override}")
    if recorded is not None and override != recorded:
        raise ValueError(
            f"{CPU_CLK_ENV}={override} does not match the recorded bitstream's CPU "
            f"clock of {recorded} Hz; unset it"
        )
    if board == "vcu118":
        without_rvy = rvy is False and not rvy_hybrid
        if vector and without_rvy and override != VCU118_VECTOR_CLOCK_FREQ:
            raise ValueError(
                "VCU118 vector builds without RVY use a fixed CPU clock of "
                f"{VCU118_VECTOR_CLOCK_FREQ} Hz; unset {CPU_CLK_ENV}"
            )
        if vector and override not in VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES:
            raise ValueError(
                f"VCU118 vector builds use a fixed CPU clock of {rated} Hz; unset "
                f"{CPU_CLK_ENV}, or for an RVY build set it to the build's "
                "--cpu-clock-hz: one of "
                + ", ".join(str(hz) for hz in VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES)
            )
        if not vector and override not in VCU118_CPU_CLOCK_HZ_CHOICES:
            raise ValueError(
                f"VCU118 uses a fixed CPU clock, or one of the slower settings of "
                f"build.py --cpu-clock-hz: unset {CPU_CLK_ENV} or set it to one of "
                + ", ".join(str(hz) for hz in VCU118_CPU_CLOCK_HZ_CHOICES)
            )
    return override, True


# These apps use the cached DDR region, which reads as zero without a wired
# controller.
DDR_APPS = frozenset(COREMARK_PRO_APP_NAMES) | {
    "amo_irq_torture",
    "cbo_mgmt_test",
    "ddr_exec_test",
    "ddr_atomic_test",
    "ddr_bench",
    "copy_pair",
    "dram_timing",
    "ddr_heap_test",
    "ddr_smc_test",
    "ddr_test",
    "ddr_walk",
    "fencei_jit_bench",
    "full_line_test",
    "l1i_set_test",
    "linux_irq_active_ddr_test",
    "linux_boot",
    "linux_irq_ddr_test",
    "linux_irq_stack_slot_test",
    "lq_stale_slot_probe",
    "nic_cmo_loopback",
    "opensbi_smoke",
    "pde_return_hazard",
    "ptw_coherence_test",
    "smc_predict_test",
    "store_fill_bench",
    "svpbmt_cmo_test",
    "tick_torture",
    "vec_crypto_exec_test",
    "vec_dot4_q4_bench",
    "vec_ff_test",
    "vec_index_test",
    "vec_mem_reserved_forms_test",
    "vec_mem_source_eew_test",
    "vec_mem_test",
    "vec_order_test",
    "vec_segment_test",
    "vec_stride_test",
    "vec_tile_lsu_test",
    "vec_vstart_reload_test",
    "x3_ecc_capture_order",
}


def board_ddr_bytes(board: str) -> int:
    """Return the DDR the board maps into the CPU's cached region, in bytes.

    The board's DDR block design, fpga/build/<board>_ddr_bd.tcl, states it once:
    the address range it assigns the CPU's AXI port (S00_AXI). linux_boot
    advertises that much memory in its device tree.
    """
    design = PROJECT_ROOT / "fpga" / "build" / f"{board}_ddr_bd.tcl"
    match = re.search(
        r"-range\s+(0x[0-9A-Fa-f]+)[\s\\]+"
        r"-target_address_space\s+\[get_bd_addr_spaces\s+S00_AXI\]",
        design.read_text(),
    )
    if match is None:
        raise ValueError(f"{design} assigns the CPU port (S00_AXI) no DDR range")
    return int(match.group(1), 16)


def linux_ddr_limit(
    ddr_bytes: int, override: str | None, rvy_hybrid: bool = False
) -> int:
    """Apply the optional smaller Linux DDR aperture.

    An RVY design keeps its capability tag table in the top 1/128 of DDR,
    where every access faults, so Linux's memory ends below it.
    """
    ddr_bytes = ddr_data_bytes(ddr_bytes, rvy_hybrid)
    if override is None:
        return ddr_bytes
    try:
        size = int(override, 0)
    except ValueError as error:
        raise ValueError(
            "FROST_LINUX_MEM_SIZE must be an integer byte count"
        ) from error
    if not 0 < size <= ddr_bytes or size % (2 << 20):
        raise ValueError(
            "FROST_LINUX_MEM_SIZE must be a positive multiple of 2 MiB within the board "
            + (
                "DDR map below the RVY design's capability tag table"
                if rvy_hybrid
                else "DDR map"
            )
        )
    return size


_SV_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_SV_LITERAL_RE = re.compile(
    r"^(?P<width>\d+)?'[sS]?(?P<radix>[bBdDhHoO])(?P<digits>[0-9a-fA-F_]+)$"
)
# The spellings _parse_sv_int reads. A SystemVerilog width, value or plain number
# never starts with "_" ("_256" is a name), but "_" may repeat or trail after the
# first digit. 0x, 0b and 0o are Python notation: int() says where "_" may go.
_SV_NUMBER_RE = re.compile(
    r"(?:[0-9][0-9_]*)?'[sS]?[bBdDhHoO][0-9a-fA-F][0-9a-fA-F_]*"  # 16'h00_ff
    r"|(?P<prefixed>[+-]?0[xXbBoO][0-9a-fA-F_]+)"  # 0x_100
    r"|[+-]?[0-9][0-9_]*"  # 1_024
)
_SV_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_$]*"
_SV_PARAM_ASSIGN_RE = re.compile(rf"(?<![\w$])({_SV_IDENTIFIER})\s*=\s*(.+)$", re.S)
_SV_NAMED_PARAM_RE = re.compile(rf"\.\s*({_SV_IDENTIFIER})\s*\(")


def _strip_sv_comments(text: str) -> str:
    """Remove SystemVerilog line and block comments."""
    return _SV_COMMENT_RE.sub("", text)


def _extract_balanced_parens(text: str, open_index: int) -> tuple[str, int]:
    """Return the substring inside balanced parentheses starting at open_index."""
    if open_index >= len(text) or text[open_index] != "(":
        raise ValueError("expected '(' in SystemVerilog parameter list")
    depth = 0
    for index in range(open_index, len(text)):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : index], index + 1
    raise ValueError("unterminated '(' in SystemVerilog parameter list")


def _split_sv_top_level_commas(text: str) -> list[str]:
    """Split a SystemVerilog parameter block on commas outside nested parens."""
    parts: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _parse_sv_int(expression: str) -> int:
    """Parse an integer literal, rejecting digits that overflow an explicit SV width."""
    token = expression.strip()
    number = _SV_NUMBER_RE.fullmatch(token)
    if number is None:
        raise ValueError(f"not an integer literal: {expression!r}")
    if number["prefixed"]:
        return int(token, 0)  # with its "_": takes 0x_100, refuses 0x100_
    cleaned = token.replace("_", "")
    match = _SV_LITERAL_RE.match(cleaned)
    if match is not None:
        base_map = {"b": 2, "d": 10, "h": 16, "o": 8}
        value = int(match["digits"], base_map[match["radix"].lower()])
        if match["width"] is not None:
            width = int(match["width"])
            if width == 0 or value.bit_length() > width:
                raise ValueError(
                    f"integer literal does not fit its width: {expression!r}"
                )
        return value
    return int(cleaned, 10)


def _parse_sv_module_param_defaults(text: str, module_name: str) -> dict[str, str]:
    """Extract parameter default expressions from a SystemVerilog module header."""
    pattern = re.compile(rf"\bmodule\s+{re.escape(module_name)}\s*#\s*\(")
    match = pattern.search(text)
    if match is None:
        return {}
    block, _ = _extract_balanced_parens(text, match.end() - 1)
    defaults: dict[str, str] = {}
    for entry in _split_sv_top_level_commas(block):
        assign = _SV_PARAM_ASSIGN_RE.search(entry.strip())
        if assign is not None:
            defaults[assign.group(1)] = assign.group(2).strip()
    return defaults


def _parse_sv_named_params(param_block: str) -> dict[str, str]:
    """Extract named parameter overrides ``.NAME(expr)`` from an instance block."""
    overrides: dict[str, str] = {}
    cursor = 0
    while True:
        match = _SV_NAMED_PARAM_RE.search(param_block, cursor)
        if match is None:
            break
        name = match.group(1)
        expr, cursor = _extract_balanced_parens(param_block, match.end() - 1)
        if name in overrides:
            raise ValueError(f"duplicate SystemVerilog parameter override .{name}")
        overrides[name] = expr.strip()
    return overrides


def board_vector_config(
    board: str,
    project_root: Path | None = None,
    *,
    vector: bool = False,
) -> tuple[int, bool]:
    """Return ``(vlen, advertise)`` derived from the board's RTL top and subsystem.

    Reads ``boards/<board>/<board>_frost.sv`` and ``boards/xilinx_frost_subsystem.sv``.
    A scalar board (``VECTOR=0``) returns ``(0, False)``; a vector board
    (``VECTOR=1``) returns ``(VLEN, bool(VECTOR_ADVERTISE))``. When ``vector``
    is true on ``vcu118``, applies the opt-in ``VECTOR=1`` / ``VECTOR_ADVERTISE=1``
    synthesis generics to the top module. Sized parameter literals must fit
    their declared width.
    """
    if board not in BOARD_CONFIG:
        raise ValueError(f"Unknown board: {board}")
    root = PROJECT_ROOT if project_root is None else project_root
    subsystem_path = root / "boards" / "xilinx_frost_subsystem.sv"
    top_path = root / "boards" / board / f"{board}_frost.sv"
    subsystem_text = _strip_sv_comments(subsystem_path.read_text(encoding="utf-8"))
    top_text = _strip_sv_comments(top_path.read_text(encoding="utf-8"))

    subsystem_defaults = _parse_sv_module_param_defaults(
        subsystem_text, "xilinx_frost_subsystem"
    )
    top_defaults = _parse_sv_module_param_defaults(top_text, f"{board}_frost")

    instances = list(re.finditer(r"\bxilinx_frost_subsystem\s*#\s*\(", top_text))
    if len(instances) != 1:
        raise ValueError(
            f"{top_path} must instantiate xilinx_frost_subsystem once "
            f"(found {len(instances)})"
        )
    instance_block, _ = _extract_balanced_parens(top_text, instances[0].end() - 1)
    instance_overrides = _parse_sv_named_params(instance_block)

    if board == "vcu118" and vector:
        if (
            instance_overrides.get("VECTOR") != "VECTOR"
            or "VECTOR" not in top_defaults
            or instance_overrides.get("VECTOR_ADVERTISE") != "VECTOR_ADVERTISE"
            or "VECTOR_ADVERTISE" not in top_defaults
        ):
            raise ValueError(
                f"{top_path}: opt-in vector requires VECTOR and VECTOR_ADVERTISE "
                "top-level parameters wired to xilinx_frost_subsystem"
            )
        top_defaults["VECTOR"] = "1'b1"
        top_defaults["VECTOR_ADVERTISE"] = "1'b1"

    fallback_defaults = {"VECTOR": "0", "VLEN": "256", "VECTOR_ADVERTISE": "0"}

    def resolve_param(name: str) -> int:
        if name in instance_overrides:
            expr = instance_overrides[name]
            # A top parameter may default to another one of the same header.
            followed: set[str] = set()
            while expr in top_defaults and expr not in followed:
                followed.add(expr)
                expr = top_defaults[expr]
        elif name in subsystem_defaults:
            expr = subsystem_defaults[name]
        else:
            expr = fallback_defaults[name]
        try:
            return _parse_sv_int(expr)
        except ValueError as exc:
            raise ValueError(
                f"{top_path}: cannot parse {name} parameter expression {expr!r}"
            ) from exc

    vector = resolve_param("VECTOR")
    advertise = resolve_param("VECTOR_ADVERTISE")
    if vector not in (0, 1):
        raise ValueError(f"{top_path}: VECTOR must be 0 or 1, got {vector}")
    if advertise not in (0, 1):
        raise ValueError(
            f"{top_path}: VECTOR_ADVERTISE must be 0 or 1, got {advertise}"
        )
    if advertise and not vector:
        raise ValueError(f"{top_path}: VECTOR_ADVERTISE=1 requires VECTOR=1")
    if not vector:
        return 0, False
    vlen = resolve_param("VLEN")
    if vlen not in SUPPORTED_VECTOR_VLENS:
        raise ValueError(
            f"{top_path}: VLEN must be one of {SUPPORTED_VECTOR_VLENS}, got {vlen}"
        )
    return vlen, bool(advertise)


def _parse_cflag_macro_tokens(
    cflags: str,
    names: frozenset[str],
    *,
    source: str,
) -> tuple[list[str], dict[str, int]]:
    """Split compiler flags and extract integer ``-DNAME=VALUE`` definitions.

    Rejects undefining, value-less defining, non-integer values, or conflicting
    definitions for any macro in ``names``. Remaining tokens are returned in
    order without the matched ``names`` definitions.
    """
    try:
        tokens = shlex.split(cflags)
    except ValueError as exc:
        raise ValueError(f"malformed {source}: {exc}") from exc

    other: list[str] = []
    values: dict[str, int] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        flag_kind: str | None = None
        spec = ""
        consumed = 1
        if token in ("-D", "-U"):
            if index + 1 < len(tokens):
                flag_kind = token
                spec = tokens[index + 1]
                consumed = 2
        elif token.startswith("-D") and len(token) > 2:
            flag_kind = "-D"
            spec = token[2:]
        elif token.startswith("-U") and len(token) > 2:
            flag_kind = "-U"
            spec = token[2:]

        if flag_kind is not None:
            name, sep, raw_value = spec.partition("=")
            if name in names:
                if flag_kind == "-U":
                    raise ValueError(f"{source} cannot undefine {name}")
                if not sep or not raw_value:
                    raise ValueError(f"{source} must assign an integer value to {name}")
                try:
                    parsed = int(raw_value, 0)
                except ValueError as exc:
                    raise ValueError(
                        f"{source} has non-integer {name}={raw_value!r}"
                    ) from exc
                if name in values and values[name] != parsed:
                    raise ValueError(
                        f"{source} defines conflicting values for {name}: "
                        f"{values[name]} vs {parsed}"
                    )
                values[name] = parsed
                index += consumed
                continue

        other.extend(tokens[index : index + consumed])
        index += consumed
    return other, values


def resolve_vector_app_config(
    app_name: str,
    board: str,
    *,
    vlen: int | None = None,
    vec_advertise: bool | None = None,
    vector: bool = False,
    project_root: Path | None = None,
) -> tuple[int, bool | None] | None:
    """Resolve effective ``(VEC_VLEN, VEC_ADVERTISE)`` for a vector-width app.

    Returns ``None`` for apps that do not take compile-time vector settings.
    For ``vec_state_test``, returns ``(vlen, advertise)`` with ``vlen`` in
    ``(0, 128, 256, 512)`` and ``advertise`` forced ``False`` when ``vlen == 0``.
    For the other ``VEC_VLEN_APPS``, returns ``(vlen, None)`` with ``vlen`` in
    ``(128, 256, 512)``.
    """
    if app_name not in VEC_VLEN_APPS:
        if vlen is not None:
            raise ValueError(
                "--vlen is only valid for vector-width applications: "
                + ", ".join(sorted(VEC_VLEN_APPS))
            )
        if vec_advertise is not None:
            raise ValueError(
                "--vec-advertise and --no-vec-advertise are only valid for "
                "vec_state_test"
            )
        return None
    if app_name not in VEC_ADVERTISE_APPS and vec_advertise is not None:
        raise ValueError(
            "--vec-advertise and --no-vec-advertise are only valid for vec_state_test"
        )

    board_vlen, board_advertise = board_vector_config(
        board, project_root=project_root, vector=vector
    )
    effective_vlen = board_vlen if vlen is None else vlen
    if app_name in VEC_ADVERTISE_APPS:
        if effective_vlen not in SUPPORTED_VEC_STATE_VLENS:
            raise ValueError(
                f"{app_name} requires --vlen in {SUPPORTED_VEC_STATE_VLENS}, "
                f"got {effective_vlen}"
            )
        if effective_vlen == 0:
            if vec_advertise:
                raise ValueError("--vec-advertise requires a nonzero --vlen")
            return 0, False
        effective_advertise = (
            board_advertise if vec_advertise is None else vec_advertise
        )
        return effective_vlen, effective_advertise

    if effective_vlen not in SUPPORTED_VECTOR_VLENS:
        raise ValueError(
            f"{app_name} requires a nonzero --vlen "
            f"({', '.join(str(v) for v in SUPPORTED_VECTOR_VLENS)}), "
            f"got {effective_vlen}"
        )
    return effective_vlen, None


def vector_app_make_vars(
    app_name: str,
    board: str,
    *,
    vlen: int | None = None,
    vec_advertise: bool | None = None,
    vector: bool = False,
    environment: Mapping[str, str] = os.environ,
    project_root: Path | None = None,
) -> dict[str, str]:
    """Return Make overrides passing vector width and advertisement in EXTRA_CFLAGS."""
    resolved = resolve_vector_app_config(
        app_name,
        board,
        vlen=vlen,
        vec_advertise=vec_advertise,
        vector=vector,
        project_root=project_root,
    )
    if resolved is None and app_name not in MATRIX_APPS:
        return {}

    # The BF16 test has a fixed VLEN 256 image.
    effective_vlen, effective_advertise = resolved or (256, None)
    # The other programs without a width setting keep their own default, or
    # the one in EXTRA_CFLAGS.
    managed = (
        frozenset({"VEC_VLEN"})
        if resolved is not None or app_name == "vec_bf16_test"
        else frozenset()
    )
    if effective_advertise is not None:
        managed = managed.union({"VEC_ADVERTISE"})
    if app_name in MATRIX_APPS:
        managed = managed.union(MATRIX_SWITCHES)
    inherited = environment.get("EXTRA_CFLAGS", "")
    other_tokens, inherited_values = _parse_cflag_macro_tokens(
        inherited, managed, source="EXTRA_CFLAGS"
    )
    if (
        "VEC_VLEN" in inherited_values
        and inherited_values["VEC_VLEN"] != effective_vlen
    ):
        raise ValueError(
            f"EXTRA_CFLAGS defines VEC_VLEN={inherited_values['VEC_VLEN']}, "
            f"which conflicts with selected VEC_VLEN={effective_vlen}; "
            f"pass --vlen {inherited_values['VEC_VLEN']} or unset EXTRA_CFLAGS"
        )
    defines = [f"-DVEC_VLEN={effective_vlen}"] if resolved is not None else []
    if effective_advertise is not None:
        want_adv = int(effective_advertise)
        if (
            "VEC_ADVERTISE" in inherited_values
            and inherited_values["VEC_ADVERTISE"] != want_adv
        ):
            flag = (
                "--vec-advertise"
                if inherited_values["VEC_ADVERTISE"]
                else "--no-vec-advertise"
            )
            raise ValueError(
                f"EXTRA_CFLAGS defines VEC_ADVERTISE={inherited_values['VEC_ADVERTISE']}, "
                f"which conflicts with selected VEC_ADVERTISE={want_adv}; "
                f"pass {flag} or unset EXTRA_CFLAGS"
            )
        defines.append(f"-DVEC_ADVERTISE={want_adv}")
    if app_name in MATRIX_APPS:
        profile = MatrixProfile.from_env(
            environment, bool(effective_vlen), effective_vlen or 256
        )
        if app_name in MATRIX_TEST_APPS and app_name not in enabled_matrix_tests(
            profile
        ):
            raise ValueError(
                f"{app_name} requires its Zvvm datapath on the selected image"
            )
        for key, value in zip(
            MATRIX_SWITCHES,
            (profile.has_state, profile.tile, profile.integer, profile.bf16),
            strict=True,
        ):
            if key in inherited_values and inherited_values[key] != int(value):
                raise ValueError(
                    f"EXTRA_CFLAGS conflicts with selected {key}={int(value)}"
                )
            if value:
                defines.append(f"-D{key}=1")
    return {"EXTRA_CFLAGS": shlex.join([*other_tokens, *defines])}


def _linux_boot_preflight() -> None:
    """Check Linux build prerequisites and warn before a cold build or fetch."""
    buildroot_makefile = PROJECT_ROOT / "linux" / "buildroot" / "Makefile"
    if not buildroot_makefile.exists():
        print(
            "Error: the Buildroot submodule (linux/buildroot) is not initialized.\n"
            "  Run: git submodule update --init linux/buildroot",
            file=sys.stderr,
        )
        sys.exit(1)

    missing = [tool for tool in ("make", "dtc") if shutil.which(tool) is None]
    if missing:
        print(
            "Error: missing host tools required to build the Linux image: "
            f"{', '.join(missing)}.\n"
            "  Install Buildroot's host dependencies (see "
            "linux/buildroot-external/README.md) or run inside the\n"
            "  frost Docker image, which ships them.",
            file=sys.stderr,
        )
        sys.exit(1)

    initramfs = PROJECT_ROOT / "linux" / "build-mmu" / "images" / "rootfs.cpio"
    if not initramfs.exists():
        print(
            "Note: no cached test initramfs found; linux_boot will build the "
            "userspace and OpenSBI from source now.\n"
            "  The first build downloads an rv64 cross toolchain and takes a few "
            "minutes; later loads reuse\n"
            "  the cached build and only repack the DDR image for this board "
            "(seconds).",
            file=sys.stderr,
        )

    # Ask debian_kernel.py for the versioned cache path (linux/README.md, "Kernel").
    if not kernel_image().exists():
        print(
            "Note: no cached Debian kernel found; linux_boot will download it "
            "now (about 130 MB, needs\n"
            "  network access) and build the NIC module for it. Later loads "
            "reuse linux/debian-kernel.",
            file=sys.stderr,
        )


def compile_app_for_board(
    app_name: str,
    app_dir: Path,
    clock_freq: int,
    coremark_iterations: int,
    make_vars: dict[str, str] | None = None,
    mem_config: str | None = None,
    debug: bool = False,
    ddr_bytes: int | None = None,
    board: str = "x3",
    vector: bool = False,
    vlen: int | None = None,
    rvy_hybrid: bool = False,
    purecap_only: bool = False,
) -> bool:
    """Compile an app with board settings and optional Make overrides.

    ddr_bytes sets the application's physical aperture from board_ddr_bytes.
    linux_boot and opensbi_smoke advertise that size or a smaller
    FROST_LINUX_MEM_SIZE override.
    Cache-geometry programs use the board's L1I and L2 capacities unless
    explicitly overridden by L1I_TEST_BYTES or FROST_L2_CACHE_BYTES for a
    custom cache configuration. For linux_boot and opensbi_smoke on a VCU118
    vector build, vlen selects the Zvl*b names in the generated device tree.
    rvy_hybrid builds for the RVY hybrid design, which runs integer programs:
    the program and Linux's memory end below the capability tag table.
    purecap_only builds for the purecap-only RVY design, whose program the
    environment selects with FROST_PURECAP=1.
    """
    env = os.environ.copy()
    if rvy_hybrid:
        env |= {"FROST_RVY": "1", "FROST_RVY_HYBRID": "1", "FROST_PURECAP": "0"}
    elif purecap_only:
        env["FROST_RVY"] = "1"
        env.pop("FROST_RVY_HYBRID", None)
    if "RISCV_PREFIX" not in env:
        env["RISCV_PREFIX"] = default_riscv_prefix(PROJECT_ROOT)

    env["FPGA_CPU_CLK_FREQ"] = str(clock_freq)
    env.setdefault("L1I_TEST_BYTES", str(BOARD_CONFIG[board]["l1i_cache_bytes"]))
    env.setdefault("FROST_L2_CACHE_BYTES", str(BOARD_CONFIG[board]["l2_cache_bytes"]))
    if app_name in {"linux_boot", "opensbi_smoke"}:
        env["FROST_LINUX_BOARD"] = board
        env["FROST_LINUX_RVY_HYBRID"] = "1" if rvy_hybrid else "0"
        if board == "vcu118":
            env["FROST_LINUX_VECTOR"] = "1" if vector else "0"
        else:
            env.pop("FROST_LINUX_VECTOR", None)
        if board == "vcu118" and vector and vlen is not None:
            env["FROST_LINUX_VLEN"] = str(vlen)
        else:
            env.pop("FROST_LINUX_VLEN", None)
    if ddr_bytes is not None:
        if not (1 << 30 <= ddr_bytes <= 1 << 37) or ddr_bytes & (ddr_bytes - 1):
            print("Error: board DDR capacity must be a power of two from 1 to 128 GiB")
            return False
        capacity_log2 = str(ddr_bytes.bit_length() - 1)
        inherited_capacity = env.get("FROST_DDR_CAPACITY_LOG2_BYTES")
        if inherited_capacity is not None and inherited_capacity != capacity_log2:
            print(
                "Error: FROST_DDR_CAPACITY_LOG2_BYTES conflicts with the board DDR map"
            )
            return False
        if (
            make_vars
            and make_vars.get("FROST_DDR_CAPACITY_LOG2_BYTES", capacity_log2)
            != capacity_log2
        ):
            print(
                "Error: application capacity override conflicts with the board DDR map"
            )
            return False
        env["FROST_DDR_CAPACITY_LOG2_BYTES"] = capacity_log2
        if app_name in {"linux_boot", "opensbi_smoke"}:
            memory_text = (make_vars or {}).get(
                "FROST_LINUX_MEM_SIZE", env.get("FROST_LINUX_MEM_SIZE")
            )
            try:
                memory_bytes = linux_ddr_limit(ddr_bytes, memory_text, rvy_hybrid)
            except ValueError as error:
                print(f"Error: {error}")
                return False
            env["FROST_LINUX_MEM_SIZE"] = str(memory_bytes)
    if app_name == "coremark":
        env["ITERATIONS"] = str(coremark_iterations)
    # MEM_CONFIG relinks eligible apps from the default BRAM into cached DDR. The
    # Makefile's ``?=`` honors this override.
    if mem_config:
        env["MEM_CONFIG"] = mem_config

    # Allow time for cold toolchain and kernel downloads. linux_boot clean
    # preserves Buildroot and kernel caches, removing only packed board outputs.
    is_linux_boot = app_name == "linux_boot"
    clean_timeout = 300 if is_linux_boot else 30
    build_timeout = 5400 if is_linux_boot else 120

    try:
        # Clean first so board and diagnostic overrides take effect.
        subprocess.run(
            ["make", "clean"],
            cwd=app_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=clean_timeout,
            check=True,
        )

        print(f"Compiling {app_name}...")
        make_command = ["make"]
        if make_vars:
            make_command.extend(f"{key}={value}" for key, value in make_vars.items())
        if debug:
            make_command.append("FROST_DEBUG=1")

        result = subprocess.run(
            make_command,
            cwd=app_dir,
            env=env,
            capture_output=False,  # Stream build progress.
            text=True,
            timeout=build_timeout,
        )

        if result.returncode != 0:
            return False

        # The simulator reads sw.mem and load_software.tcl reads sw.txt.
        sw_mem = app_dir / "sw.mem"
        if not sw_mem.exists():
            print(f"Error: sw.mem not created for {app_name}", file=sys.stderr)
            return False
        sw_txt = app_dir / "sw.txt"
        if not sw_txt.exists():
            print(f"Error: sw.txt not created for {app_name}", file=sys.stderr)
            return False

        return True

    except subprocess.TimeoutExpired:
        print(f"Error: Compilation timed out for {app_name}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"Error compiling {app_name}: {e}", file=sys.stderr)
        return False


def _build_config_fields(config_bytes: bytes) -> dict[str, str]:
    """Return the fields of a .frost-build-config.bin stamp."""
    config: dict[str, str] = {}
    for field in config_bytes.decode().strip().split("|"):
        key, separator, value = field.partition("=")
        if not separator or key in config:
            raise ValueError("invalid or duplicate prebuilt Make configuration field")
        config[key] = value.strip()
    return config


def purecap_only_app_error(
    app_name: str, skip_build: bool, environment: Mapping[str, str]
) -> str | None:
    """Why the purecap-only RVY design cannot take this load, or None.

    That design runs purecap code only, and every RVY design keeps its tag
    table where ddr_walk and the X3 ECC capture test reach.
    """
    if app_name in {"ddr_walk", "x3_ecc_capture_order"}:
        return (
            f"{app_name} covers all of DDR, and the RVY design's capability tag "
            "table is there; it needs an image built with --no-rvy"
        )
    if app_name in {"linux_boot", "opensbi_smoke"}:
        return (
            f"{app_name} runs integer software, which the purecap-only RVY design "
            "does not run"
        )
    if not skip_build and environment.get("FROST_PURECAP", "").strip() != "1":
        return (
            "the recorded VCU118 bitstream is the purecap-only RVY design, which "
            "runs purecap code only: set FROST_PURECAP=1 and FROST_RVY_LLVM for a "
            "purecap build"
        )
    return None


def _read_build_config(app_dir: Path) -> dict[str, str]:
    """Return an app's build stamp fields, or {} without a readable stamp."""
    try:
        return _build_config_fields((app_dir / ".frost-build-config.bin").read_bytes())
    except (OSError, ValueError):
        return {}


def is_purecap_build(config: Mapping[str, str]) -> bool:
    """Return whether a build stamp is of an RVY purecap program."""
    return config.get("LINKER_SCRIPT", "").endswith("_purecap.ld")


def image_design_error(
    app_dir: Path,
    config: Mapping[str, str],
    *,
    rvy_hybrid: bool,
    purecap_only: bool | None,
) -> str | None:
    """Why the built bare-metal image does not fit the design, or None.

    ``config`` is the image's build stamp: it tells integer from purecap code,
    and whether an integer program was built for an RVY design. Assembly-only
    and CoreMark-PRO builds have the same code on every design. purecap_only is
    None without a recorded design, where a design that is not the hybrid one
    may be either.
    """
    flags = config.get("CFLAGS", "").split()
    if is_purecap_build(config):
        hybrid_start = "-DFROST_PURECAP_HYBRID" in flags
        if rvy_hybrid and hybrid_start:
            return None
        if not rvy_hybrid and not hybrid_start and purecap_only is not False:
            return None
        design = (
            "the RVY hybrid design"
            if rvy_hybrid
            else "the purecap-only RVY design"
            if purecap_only
            else "a design without RVY"
        )
        return f"{app_dir.name} holds a purecap image that {design} does not run"
    if purecap_only:
        return (
            f"{app_dir.name} holds an integer image; the purecap-only RVY design "
            "runs purecap code only"
        )
    if "CFLAGS" in config and ("-DFROST_RVY_DESIGN=1" in flags) != rvy_hybrid:
        design = "an RVY design" if rvy_hybrid else "a design without RVY"
        return (
            f"{app_dir.name} was not built for {design}; run --build-only first, "
            "with the matching --rvy-hybrid or --no-rvy-hybrid"
        )
    return None


def _image_bytes(path: Path, capacity: int) -> int:
    """Count the bytes loaded by a dense JTAG image, one word per line."""
    size = 0
    with path.open() as image:
        for line in image:
            if not re.fullmatch(r"[0-9a-fA-F]{8}\n?", line):
                raise ValueError(f"{path.name} contains invalid 32-bit image words")
            size += 4
            if size > capacity:
                raise ValueError(f"{path.name} exceeds its {capacity}-byte window")
    return size


def inspect_debug_elf(
    elf: bytes,
    require_dwarf: bool,
    *,
    ddr_image_bytes: int | None = None,
    ddr_bytes: int = 1 << 30,
    tag_table: bool = False,
) -> tuple[int, bool, bool]:
    """Return (entry, has_main, writable_ddr) for a bare-metal ELF.

    ``ddr_bytes`` is the usable part of the DDR bank. ``tag_table`` says the
    design keeps capability tags above it: then every load segment's memory,
    zero fill and load address included, and the heap must end below it too.

    ``has_main`` is true when a ``main`` symbol lies inside an executable
    section, and ``writable_ddr`` when the ELF initializes writable data in the
    board DDR region starting at 0x8000_0000. When supplied, the dense image
    must cover all initialized DDR bytes. Every table, string, and payload
    access is bounds-checked. Extended ELF section counts are not supported;
    these small bare-metal images do not use them. A malformed ELF must fail
    before target discovery.
    """
    if (
        len(elf) < 64
        or elf[:7] != b"\x7fELF\x02\x01\x01"
        or struct.unpack_from("<HHI", elf, 16) != (2, 243, 1)
    ):
        raise ValueError("sw.elf must be a little-endian RV64 executable ELF")

    def payload(offset: int, size: int) -> bytes:
        if offset > len(elf) or size > len(elf) - offset:
            raise ValueError("invalid ELF payload bounds")
        return elf[offset : offset + size]

    def string(table: bytes, offset: int) -> bytes:
        if offset >= len(table):
            raise ValueError("invalid ELF string offset")
        end = table.find(b"\0", offset)
        if end < 0:
            raise ValueError("unterminated ELF string")
        return table[offset:end]

    entry, program_offset, section_offset = struct.unpack_from("<QQQ", elf, 24)
    header_size, program_size, program_count, section_size, count, names_index = (
        struct.unpack_from("<HHHHHH", elf, 52)
    )
    if header_size != 64 or section_size < 64 or not count or names_index >= count:
        raise ValueError("invalid ELF section table")
    payload(section_offset, section_size * count)
    sections = [
        struct.unpack_from("<IIQQQQIIQQ", elf, section_offset + section_size * index)
        for index in range(count)
    ]
    names_header = sections[names_index]
    if names_header[1] != 3:
        raise ValueError("invalid ELF section-name table")
    names = payload(names_header[4], names_header[5])
    nonempty_sections: set[bytes] = set()
    writable_ddr = False

    def initializes_ddr(address: int, size: int) -> bool:
        # Both bare-metal linkers load initialized DDR in place. Gaps
        # before a section consume space in the dense image as well.
        base = 0x80000000
        end = address + size
        if not size or end <= base:
            return False
        if address < base or end > base + ddr_bytes:
            raise ValueError("initialized ELF data outside the board DDR window")
        if ddr_image_bytes == 0:
            raise ValueError("sw_ddr.txt is empty but the ELF initializes DDR")
        if ddr_image_bytes is not None and end - base > ddr_image_bytes:
            raise ValueError(
                f"sw_ddr.txt covers {ddr_image_bytes} bytes but the ELF needs "
                f"at least {end - base} bytes"
            )
        return True

    for section in sections:
        name = string(names, section[0])
        kind, flags, address, offset, size = section[1:6]
        if kind != 8:  # SHT_NOBITS has no file payload.
            payload(offset, size)
            if size:
                nonempty_sections.add(name)
            if flags & 2 and initializes_ddr(address, size):
                writable_ddr |= bool(flags & 1)
    if require_dwarf and not {b".debug_info", b".debug_line"} <= nonempty_sections:
        raise ValueError("debug ELF lacks nonempty .debug_info or .debug_line")

    # Also check load segments, which catch initialized data under an unusual
    # section name. The DDR image is loaded in place, so restarting at crt0
    # cannot restore DDR data the program has already changed.
    if program_count:
        if program_size < 56 or program_count == 0xFFFF:
            raise ValueError("invalid ELF program table")
        payload(program_offset, program_size * program_count)
        for index in range(program_count):
            kind, flags, offset, address, physical, size, memory_size, _align = (
                struct.unpack_from(
                    "<IIQQQQQQ", elf, program_offset + program_size * index
                )
            )
            payload(offset, size)
            if kind == 1:
                if size > memory_size:
                    raise ValueError("invalid ELF load segment size")
                if tag_table:
                    for start in (address, physical):
                        end = start + memory_size
                        if memory_size and end > 0x80000000 + ddr_bytes:
                            raise ValueError(
                                "ELF load segment reaches the RVY design's "
                                "capability tag table"
                            )
                if initializes_ddr(address, size):
                    writable_ddr |= bool(flags & 2)

    has_main = False
    for section in sections:
        if section[1] not in (2, 11):  # SHT_SYMTAB / SHT_DYNSYM
            continue
        offset, size, linked, symbol_size = (
            section[4],
            section[5],
            section[6],
            section[9],
        )
        if (
            symbol_size < 24
            or size % symbol_size
            or linked >= count
            or sections[linked][1] != 3
        ):
            raise ValueError("invalid ELF symbol table")
        strings = payload(sections[linked][4], sections[linked][5])
        for cursor in range(offset, offset + size, symbol_size):
            name, info, _other, defined, value, _size = struct.unpack_from(
                "<IBBHQQ", elf, cursor
            )
            symbol_name = string(strings, name)
            if (
                tag_table
                and symbol_name == b"_heap_end"
                and value > 0x80000000 + ddr_bytes
            ):
                raise ValueError(
                    "the heap reaches the RVY design's capability tag table"
                )
            if (
                symbol_name != b"main"
                or info & 15 not in (0, 2)
                or not 0 < defined < count
            ):
                continue
            target = sections[defined]
            if target[2] & 4 and target[3] <= value < target[3] + target[5]:
                has_main = True
    return entry, has_main, writable_ddr


def validate_prebuilt_app(
    app_dir: Path,
    clock_freq: int,
    mem_config: str,
    debug: bool,
    *,
    app_name: str | None = None,
    make_vars: Mapping[str, str] | None = None,
    coremark_iterations: int | None = None,
    ddr_bytes: int | None = None,
    tag_table: bool = False,
) -> dict[str, str]:
    """Validate a bare-metal build and describe how a debugger can safely start it.

    ``tag_table`` bounds the images below the RVY design's capability tags.
    This checks the current files and settings, not whether they match the
    sources. Callers must keep the directory unchanged until loading finishes.
    The returned hash lets a later --skip-build require this exact Make
    configuration. Application aliases pass ``app_name`` with their registry
    build directory.
    """
    app_name = app_name or app_dir.name
    if app_name not in DEBUG_APPS:
        raise ValueError(
            DEBUG_UNSUPPORTED.get(app_name, "Unsupported debug application")
        )
    for name in ("sw.elf", "sw.txt", "sw_ddr.txt", ".frost-build-config.bin"):
        if not (app_dir / name).is_file():
            raise ValueError(
                f"missing prebuilt file: {app_dir / name}; run --build-only first"
            )
    config_bytes = (app_dir / ".frost-build-config.bin").read_bytes()
    config = _build_config_fields(config_bytes)
    effective_memory = "ddr" if app_name in FORCED_DDR_APPS else mem_config
    required = {
        "MEM_CONFIG": effective_memory,
        "FROST_DEBUG": str(int(debug)),
        "FPGA_CPU_CLK_FREQ": str(clock_freq),
    }
    if effective_memory not in ("bram", "ddr"):
        raise ValueError("prebuilt memory mode must be bram or ddr")
    if is_coremark_pro_program(app_name):
        if make_vars is None:
            raise ValueError(
                "CoreMark-PRO prebuilt validation requires the selected workload/run mode"
            )
        for key in ("WORKLOAD", "COREMARK_PRO_RUN_ARGS", "COREMARK_PRO_OFFICIAL"):
            if key not in make_vars:
                raise ValueError(f"CoreMark-PRO build contract is missing {key}")
            required[key] = make_vars[key]
        for key in (
            "COREMARK_PRO_TRACE",
            "COREMARK_PRO_CACHE_COUNTERS",
            "FROST_MALLOC_DISABLE_FREE",
            "FROST_MALLOC_GUARD_FREE",
            "FROST_MALLOC_EVICT_FREE",
            "FROST_MEMORY_FENCE_WRITES",
        ):
            required[key] = make_vars.get(key, os.environ.get(key, "0"))
    if any(config.get(key) != value for key, value in required.items()):
        raise ValueError(
            "prebuilt memory mode, debug profile, CPU clock, or workload options differ; run --build-only first"
        )
    if app_name == "coremark":
        seed_flags = frozenset({"PERFORMANCE_RUN", "VALIDATION_RUN", "PROFILE_RUN"})
        _, defines = _parse_cflag_macro_tokens(
            config.get("CFLAGS", ""),
            seed_flags | {"ITERATIONS"},
            source="prebuilt CoreMark CFLAGS",
        )
        seed_set = os.environ.get("COREMARK_SEED_SET", "performance")
        enabled = {name for name in seed_flags if defines.get(name)}
        if seed_set not in CRCS or enabled != {f"{seed_set.upper()}_RUN"}:
            raise ValueError(
                "prebuilt CoreMark seed set differs; run --build-only first"
            )
        if (
            coremark_iterations is not None
            and defines.get("ITERATIONS") != coremark_iterations
        ):
            raise ValueError(
                "prebuilt CoreMark iterations differ; run --build-only first"
            )
    if app_name in VEC_VLEN_APPS:
        if make_vars is None or "EXTRA_CFLAGS" not in make_vars:
            raise ValueError(
                f"{app_name} prebuilt validation requires the selected vector settings"
            )
        managed = (
            frozenset({"VEC_VLEN", "VEC_ADVERTISE"})
            if app_name in VEC_ADVERTISE_APPS
            else frozenset({"VEC_VLEN"})
        )
        _, expected_vector = _parse_cflag_macro_tokens(
            make_vars["EXTRA_CFLAGS"], managed, source="vector make_vars"
        )
        if "VEC_VLEN" not in expected_vector or (
            app_name in VEC_ADVERTISE_APPS and "VEC_ADVERTISE" not in expected_vector
        ):
            raise ValueError(
                f"{app_name} build contract is missing required vector macro settings"
            )
        allowed_vlens = (
            SUPPORTED_VEC_STATE_VLENS
            if app_name in VEC_ADVERTISE_APPS
            else SUPPORTED_VECTOR_VLENS
        )
        if expected_vector["VEC_VLEN"] not in allowed_vlens:
            raise ValueError(
                f"{app_name} build contract has unsupported VEC_VLEN="
                f"{expected_vector['VEC_VLEN']}"
            )
        if app_name in VEC_ADVERTISE_APPS:
            if expected_vector["VEC_ADVERTISE"] not in (0, 1):
                raise ValueError(
                    f"{app_name} build contract has unsupported VEC_ADVERTISE="
                    f"{expected_vector['VEC_ADVERTISE']}"
                )
            if expected_vector["VEC_VLEN"] == 0 and expected_vector["VEC_ADVERTISE"]:
                raise ValueError(
                    f"{app_name} build contract cannot set VEC_ADVERTISE=1 with VEC_VLEN=0"
                )
        _, built_vector = _parse_cflag_macro_tokens(
            config.get("CFLAGS", ""), managed, source="prebuilt CFLAGS"
        )
        if any(built_vector.get(k) != v for k, v in expected_vector.items()):
            raise ValueError(
                "prebuilt vector length or advertisement differs; run --build-only first"
            )
    if app_name in MATRIX_APPS:
        managed = frozenset(MATRIX_SWITCHES)
        _, expected = _parse_cflag_macro_tokens(
            (make_vars or {}).get("EXTRA_CFLAGS", ""),
            managed,
            source="vector make_vars",
        )
        _, actual = _parse_cflag_macro_tokens(
            config.get("CFLAGS", ""), managed, source="prebuilt CFLAGS"
        )
        if any(expected.get(key, 0) != actual.get(key, 0) for key in managed):
            raise ValueError(
                "prebuilt Zvvm configuration differs, run --build-only first"
            )
    if not _image_bytes(app_dir / "sw.txt", 256 << 10):
        raise ValueError("sw.txt is empty")
    aperture = ddr_data_bytes(
        ddr_bytes if ddr_bytes is not None else 1 << 30, tag_table
    )
    image_bytes = _image_bytes(app_dir / "sw_ddr.txt", aperture)
    entry, has_main, writable_ddr = inspect_debug_elf(
        (app_dir / "sw.elf").read_bytes(),
        debug,
        ddr_image_bytes=image_bytes,
        ddr_bytes=aperture,
        tag_table=tag_table,
    )
    if effective_memory == "ddr" and not image_bytes:
        raise ValueError("sw_ddr.txt is empty")
    # Only common.mk builds consume the board aperture through CFLAGS.
    # Recognize standalone_asm.mk by its own fields so a damaged common.mk
    # stamp missing CFLAGS cannot bypass the capacity check.
    standalone_asm = (
        "CFLAGS" not in config and "ASM_FLAGS" in config and "ASM_SRC" in config
    )
    capacity = "FROST_DDR_CAPACITY_LOG2_BYTES"
    _, definitions = _parse_cflag_macro_tokens(
        config.get("CFLAGS", ""), frozenset({capacity}), source="prebuilt CFLAGS"
    )
    if capacity in definitions or (
        ddr_bytes is not None
        and not standalone_asm
        and not is_coremark_pro_program(app_name)
    ):
        if ddr_bytes is None or definitions.get(capacity) != ddr_bytes.bit_length() - 1:
            raise ValueError(
                "prebuilt DDR capacity is missing or differs from the board map. Run --build-only first"
            )
    strategy = "attach"
    if effective_memory == "bram" and entry == 0 and not writable_ddr:
        strategy = "main" if has_main else "reset"
    return {
        "app": app_name,
        "appDirectory": str(app_dir.resolve()),
        "elf": str((app_dir / "sw.elf").resolve()),
        "effectiveMemory": effective_memory,
        "startStrategy": strategy,
        "buildConfigSha256": hashlib.sha256(config_bytes).hexdigest(),
    }


_STOP_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)


def run_vivado(command: list[str]) -> None:
    """Run Vivado in a dedicated process group and clean up the group before reaping its leader."""
    stops = {s for s in _STOP_SIGNALS if signal.getsignal(s) != signal.SIG_IGN}
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, stops | {signal.SIGCHLD})
    # Leave previously blocked stop signals pending for the caller.
    stops -= old_mask
    # An ignored SIGCHLD would reap the leader before killpg.
    old_chld = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    stopped: Any = None
    try:
        process = subprocess.Popen(
            command,
            start_new_session=True,
            preexec_fn=lambda: signal.pthread_sigmask(signal.SIG_SETMASK, old_mask),
        )
        try:
            # Keep the leader waitable to reserve the group ID until SIGKILL.
            options = os.WEXITED | os.WNOWAIT | os.WNOHANG
            while not stopped and not os.waitid(os.P_PID, process.pid, options):
                event = signal.sigwaitinfo(stops | {signal.SIGCHLD})
                if event.si_signo != signal.SIGCHLD:
                    stopped = event
        finally:
            os.killpg(process.pid, signal.SIGKILL)
            returncode = process.wait()
        if stopped:
            # Deliver the stop after cleaning up the Vivado group.
            signal.raise_signal(stopped.si_signo)
    finally:
        signal.signal(signal.SIGCHLD, old_chld)
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    if returncode:
        raise subprocess.CalledProcessError(returncode, command)


def main() -> None:
    """Build the application and load its images over JTAG."""
    parser = argparse.ArgumentParser(
        description="Build a software application and load its low-BRAM and optional "
        "DDR images over JTAG"
    )
    parser.add_argument(
        "board",
        choices=list(BOARD_CONFIG.keys()),
        help="Target FPGA board",
    )
    parser.add_argument(
        "software_app",
        nargs="?",
        choices=VALID_APPS,
        help="Software application to load",
    )
    parser.add_argument(
        "remote_host",
        nargs="?",
        default="",
        help="Remote server hostname or IP (port 3121 will be used)",
    )
    parser.add_argument(
        "--vivado-path",
        default="vivado",
        help="Path to Vivado executable (default: vivado from PATH)",
    )
    parser.add_argument(
        "--ddr",
        action="store_true",
        help=(
            "Build the application to run from the cached DDR region "
            "(MEM_CONFIG=ddr). This requires a board with DDR and is the "
            "default for coremark_pro_cjpeg."
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Build supported bare-metal C or assembly applications with DWARF (C uses -Og and no unrolling)",
    )
    build_mode = parser.add_mutually_exclusive_group()
    build_mode.add_argument(
        "--build-only",
        action="store_true",
        help="Compile and validate images without JTAG. For VCU118 use "
        "--target-exact and the same server to read a specific programmed profile. "
        "Otherwise use the offline record or default work image.",
    )
    build_mode.add_argument(
        "--skip-build",
        action="store_true",
        help="Load validated bare-metal files without rebuilding; keep app files unchanged",
    )
    parser.add_argument(
        "--expected-build-config-sha256",
        help="With --skip-build, require the configuration hash reported by "
        "--build-only for a single-ELF application",
    )
    coremark_pro_mode = parser.add_mutually_exclusive_group()
    coremark_pro_mode.add_argument(
        "-v0",
        dest="coremark_pro_mode",
        action="store_const",
        const="performance",
        help=(
            "CoreMark-PRO performance sample with validation disabled and "
            "hardware-sized iteration presets"
        ),
    )
    coremark_pro_mode.add_argument(
        "-v1",
        dest="coremark_pro_mode",
        action="store_const",
        const="validation",
        help=(
            "CoreMark-PRO validation run: enable official result checking "
            "(iterations collapse to one validation pass)"
        ),
    )
    parser.add_argument(
        "--coremark-pro-submission-iters",
        type=int,
        metavar="N",
        help="build one full DDR sample with N iterations for sweep_coremark_pro.py --official",
    )
    coremark_pro_diagnostic = parser.add_mutually_exclusive_group()
    coremark_pro_diagnostic.add_argument(
        "--coremark-pro-disable-free",
        action="store_true",
        help=(
            "Diagnostic only: build CoreMark-PRO with free() disabled to isolate "
            "heap reuse/cache coherency issues"
        ),
    )
    coremark_pro_diagnostic.add_argument(
        "--coremark-pro-guard-free",
        action="store_true",
        help=(
            "Diagnostic only: build CoreMark-PRO with invalid-free guards to "
            "skip bogus frees while preserving normal heap reuse"
        ),
    )
    parser.add_argument(
        "--coremark-pro-evict-free",
        action="store_true",
        help=(
            "Diagnostic only: before free() returns a CoreMark-PRO heap block to "
            "the freelist, evict its dwords from the load-queue L0 (assumes the "
            "default 512-entry L0, override FROST_MALLOC_EVICT_L0_DEPTH for other builds)"
        ),
    )
    parser.add_argument(
        "--coremark-pro-fence-writes",
        action="store_true",
        help=(
            "Diagnostic only: insert RISC-V fences after FROST libc string and "
            "bulk-memory writes used by CoreMark-PRO"
        ),
    )
    parser.add_argument(
        "--coremark-pro-parser-gen-ref",
        action="store_true",
        help=(
            "Diagnostic only: for coremark_pro_parser, ask the workload to print "
            "the computed parser reference CRC using -D=-g1"
        ),
    )
    parser.add_argument(
        "--coremark-pro-trace",
        action="store_true",
        help=(
            "Enable the crt0 early-boot UART trace markers "
            "(COREMARK_PRO_TRACE=1): distinguishes a hang before main() "
            "from one inside the workload"
        ),
    )
    parser.add_argument(
        "--coremark-pro-parser-size",
        type=int,
        metavar="BYTES",
        help=(
            "Diagnostic only: for coremark_pro_parser, override the generated XML "
            "size and print the computed reference CRC"
        ),
    )
    parser.add_argument(
        "--vlen",
        type=int,
        choices=SUPPORTED_VEC_STATE_VLENS,
        default=None,
        metavar="BITS",
        help=(
            "Vector length in bits (128, 256, or 512; or 0 for scalar "
            "vec_state_test) for vector-width applications, and for linux_boot "
            "on a vcu118 --vector build made with build.py --vlen "
            "(default: use the selected VCU118 target's recorded width when "
            "available, otherwise the RTL default)"
        ),
    )
    parser.add_argument(
        "--vec-advertise",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Override whether vec_state_test expects misa.V to be set "
            "(default: match the selected board's RTL, or off when --vlen 0)"
        ),
    )
    parser.add_argument(
        "--vector",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "The image has the vector unit (default VLEN 256 unless --vlen selects "
            "128 or 512, misa.V advertised, vector apps other than vec_bf16_test "
            f"enabled, V in Linux DTB; {VCU118_VECTOR_CLOCK_FREQ} Hz CPU clock with "
            "--no-rvy-hybrid; "
            "default: on, but off for vcu118 with --no-rvy-hybrid)"
        ),
    )
    parser.add_argument(
        "--rvy-hybrid",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "The programmed image has the RVY hybrid design, build.py's default: "
            "programs and Linux keep off its capability tag table, and Linux's "
            "device tree names its extensions (default: FROST_LINUX_RVY_HYBRID, "
            "else the recorded VCU118 image's setting, else on). Pass "
            "--no-rvy-hybrid for an image built with --no-rvy"
        ),
    )
    add_target_args(parser, managed=True)
    args = parser.parse_args()
    validate_target_args(parser, args)
    env_rvy_hybrid = (
        ""
        if args.list_targets
        else os.environ.get("FROST_LINUX_RVY_HYBRID", "").strip()
    )
    if env_rvy_hybrid not in ("", "0", "1"):
        parser.error("FROST_LINUX_RVY_HYBRID must be 0 or 1")
    if args.rvy_hybrid is None and env_rvy_hybrid:
        args.rvy_hybrid = env_rvy_hybrid == "1"
    elif env_rvy_hybrid and args.rvy_hybrid != (env_rvy_hybrid == "1"):
        parser.error("FROST_LINUX_RVY_HYBRID conflicts with --rvy-hybrid")
    if args.board == "x3" and args.vector is False:
        parser.error("--no-vector is only supported for vcu118")
    design_options = args.vector is not None or args.rvy_hybrid is not None
    if args.vector is None and args.board == "vcu118":
        args.vector = DEFAULT_RVY if args.rvy_hybrid is None else args.rvy_hybrid
    vcu118_vector = args.board == "vcu118" and bool(args.vector)
    if args.software_app is not None and args.software_app not in valid_apps_for_board(
        args.board, vector=vcu118_vector
    ):
        hint = (
            " (pass --vector for a VCU118 vector build)"
            if args.board == "vcu118"
            and not vcu118_vector
            and args.software_app in valid_apps_for_board("vcu118", vector=True)
            else ""
        )
        parser.error(f"{args.software_app} is not supported on {args.board}{hint}")
    if args.software_app == "ddr_test" and args.ddr:
        parser.error(
            "ddr_test requires BRAM execution to keep its DDR scratch area free"
        )
    if args.software_app == "bootrom" and args.ddr:
        parser.error("bootrom requires VCU118 and BRAM execution")
    if args.software_app == "x3_ue_each_ddr_read" and args.ddr:
        parser.error("x3_ue_each_ddr_read requires BRAM execution")
    if args.expected_build_config_sha256 is not None:
        if not args.skip_build:
            parser.error("--expected-build-config-sha256 requires --skip-build")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", args.expected_build_config_sha256):
            parser.error(
                "--expected-build-config-sha256 must contain 64 hexadecimal digits"
            )
    target_options = dict(
        hw_server_url=args.hw_server_url,
        target_exact=args.target_exact,
        non_interactive=args.non_interactive,
    )
    if args.list_targets and (
        args.build_only
        or args.skip_build
        or args.debug
        or args.vlen is not None
        or args.vec_advertise is not None
        or design_options
    ):
        parser.error("--list-targets cannot be combined with build/debug options")

    # Listing targets does not require an application.
    if args.list_targets:
        select_target(
            args.vivado_path,
            args.remote_host,
            list_only=True,
            board=args.board,
            **target_options,
        )
        return

    if not args.software_app:
        parser.error("software_app is required unless using --list-targets")
    mem_config = "ddr" if args.ddr else os.environ.get("MEM_CONFIG")
    if mem_config not in (None, "bram"):
        if args.software_app == "irq_take_hold_test":
            parser.error("irq_take_hold_test requires BRAM execution")
        if args.software_app in {"ddr_walk", "x3_ecc_capture_order"}:
            parser.error(
                f"{args.software_app} must run from BRAM to preserve initialized DDR"
            )
    if (args.debug or args.skip_build) and args.software_app not in DEBUG_APPS:
        parser.error(f"'{args.software_app}': {DEBUG_UNSUPPORTED[args.software_app]}")

    is_coremark_pro = is_coremark_pro_program(args.software_app)
    if is_coremark_pro and args.coremark_pro_mode is None:
        parser.error(
            "CoreMark-PRO workloads require either -v0 or -v1. Use -v0 for "
            "performance samples with hardware-sized iterations and -v1 "
            "for validation runs that check workload correctness."
        )
    if not is_coremark_pro and args.coremark_pro_mode is not None:
        parser.error("-v0 and -v1 are only valid for CoreMark-PRO workloads")
    diagnostics = (
        args.coremark_pro_disable_free
        or args.coremark_pro_guard_free
        or args.coremark_pro_evict_free
        or args.coremark_pro_fence_writes
        or args.coremark_pro_trace
        or args.coremark_pro_parser_gen_ref
        or args.coremark_pro_parser_size is not None
    )
    if args.coremark_pro_submission_iters is not None and (
        not is_coremark_pro
        or not args.ddr
        or diagnostics
        or args.debug
        or not 1 <= args.coremark_pro_submission_iters < 2**31
    ):
        parser.error(
            "submission samples require CoreMark-PRO, --ddr, a positive iteration count and no diagnostics"
        )
    if not is_coremark_pro and diagnostics:
        parser.error(
            "CoreMark-PRO diagnostic flags are only valid for CoreMark-PRO workloads"
        )
    if args.coremark_pro_disable_free and args.coremark_pro_evict_free:
        parser.error(
            "--coremark-pro-evict-free has no effect with --coremark-pro-disable-free"
        )
    if args.coremark_pro_parser_size is not None and args.coremark_pro_parser_size <= 0:
        parser.error("--coremark-pro-parser-size must be positive")
    if (
        args.coremark_pro_parser_gen_ref or args.coremark_pro_parser_size is not None
    ) and args.software_app != "coremark_pro_parser":
        parser.error("parser diagnostics are only valid for coremark_pro_parser")
    if (
        args.coremark_pro_parser_gen_ref or args.coremark_pro_parser_size is not None
    ) and args.coremark_pro_mode != "validation":
        parser.error("parser reference diagnostics require -v1 validation mode")

    # Reject DDR applications on a BRAM-only board instead of loading an image
    # whose cached address range reads as zero.
    if (args.ddr or args.software_app in DDR_APPS) and not BOARD_CONFIG[args.board][
        "has_ddr"
    ]:
        parser.error(
            f"'{args.software_app}' uses the DDR-backed cached region, which "
            f"board '{args.board}' does not provide in this bitstream."
        )
    if args.software_app == "coremark_pro_cjpeg":
        if mem_config == "bram":
            parser.error("Official cjpeg requires DDR (MEM_CONFIG=ddr).")
        if mem_config is None:
            mem_config = "ddr"

    coremark_pro_error = coremark_pro_hardware_error(args.software_app)
    if coremark_pro_error is not None:
        parser.error(
            f"'{args.software_app}' is not supported by the current official "
            f"CoreMark-PRO hardware flow: {coremark_pro_error}."
        )

    def choose_target() -> str:
        selected = select_target(
            args.vivado_path,
            args.remote_host,
            target_pattern=args.target,
            board=args.board,
            **target_options,
        )
        if not selected:
            parser.error("a hardware target is required")
        return selected

    def read_profile(target: str | None) -> dict[str, Any] | None:
        if target is None:
            vcu118_meta = read_vcu118_bitstream_metadata(PROJECT_ROOT)
            return vcu118_meta
        return Vcu118Target(
            PROJECT_ROOT,
            target,
            remote_host=args.remote_host,
            hw_server_url=args.hw_server_url,
        ).read()

    recorded_clock: int | None = None
    # Whether the recorded design runs purecap code only; None when unknown.
    purecap_only: bool | None = None
    # Whether the recorded design has capabilities; None when unknown.
    recorded_rvy: bool | None = None
    image_switches: dict[str, str] = {}

    def check_vcu118_image(target: str | None) -> int | None:
        """Check the selected image profile and return its vector width."""
        nonlocal recorded_clock, purecap_only, recorded_rvy
        try:
            vcu118_meta = read_profile(target)
            if vcu118_meta is not None:
                for name, value in recorded_switches(vcu118_meta).items():
                    if os.environ.get(name, value) != value:
                        parser.error(f"{name} disagrees with the recorded VCU118 image")
                    image_switches[name] = value
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if vcu118_meta is not None:
            recorded_clock = int(vcu118_meta["cpu_clock_hz"])
            recorded_hybrid = bool(vcu118_meta.get("rvy_hybrid", False))
            recorded_rvy = bool(vcu118_meta.get("rvy", False)) or recorded_hybrid
            purecap_only = bool(vcu118_meta.get("rvy", False)) and not recorded_hybrid
            if purecap_only:
                error = purecap_only_app_error(
                    args.software_app, args.skip_build, os.environ
                )
                if error is not None:
                    parser.error(error)
            if args.rvy_hybrid is None:
                args.rvy_hybrid = recorded_hybrid
            elif args.rvy_hybrid != recorded_hybrid:
                parser.error(
                    "recorded VCU118 bitstream is an RVY hybrid build; pass --rvy-hybrid"
                    if recorded_hybrid
                    else "recorded VCU118 bitstream is not an RVY hybrid build; pass "
                    "--no-rvy-hybrid"
                )
            if vcu118_meta["vector"]:
                if args.vector is False:
                    parser.error(
                        f"recorded VCU118 bitstream is a vector build "
                        f"(VLEN={vcu118_meta['vlen']}); pass --vector instead of --no-vector"
                    )
                if args.vector is None:
                    parser.error(
                        f"recorded VCU118 bitstream is a vector build "
                        f"(VLEN={vcu118_meta['vlen']}); pass --vector"
                    )
                return int(vcu118_meta["vlen"])
            elif args.vector is True:
                parser.error(
                    "recorded VCU118 bitstream is scalar (not built with --vector); "
                    "pass --no-vector"
                )
            elif args.vlen and args.software_app in VEC_VLEN_APPS:
                parser.error("recorded scalar VCU118 image requires --vlen 0")
        return None

    # Only a vector build needs the selected cable's width to resolve options.
    # An exact name also permits a target-specific offline build.
    selected_target = None
    meta_vlen = None
    if args.board == "vcu118" and args.build_only:
        meta_vlen = check_vcu118_image(args.target_exact)
    elif vcu118_vector:
        selected_target = choose_target()
        meta_vlen = check_vcu118_image(selected_target)

    # The firmware payloads use the recorded vector length in their device tree.
    linux_vlen: int | None = None
    if args.software_app == "linux_boot":
        if args.vlen is not None:
            if not vcu118_vector:
                parser.error("--vlen with linux_boot needs a vcu118 --vector build")
            if args.vlen not in SUPPORTED_VECTOR_VLENS:
                parser.error(
                    "--vlen with linux_boot must be one of "
                    + ", ".join(str(v) for v in SUPPORTED_VECTOR_VLENS)
                )
            if meta_vlen is not None and args.vlen != meta_vlen:
                parser.error(
                    f"--vlen {args.vlen} does not match recorded VCU118 bitstream "
                    f"VLEN {meta_vlen}"
                )
            linux_vlen = args.vlen
        elif vcu118_vector and meta_vlen is not None:
            linux_vlen = meta_vlen

        raw_env_vlen = os.environ.get("FROST_LINUX_VLEN", "").strip()
        if raw_env_vlen:
            if not vcu118_vector:
                parser.error(
                    "FROST_LINUX_VLEN with linux_boot needs a vcu118 --vector build"
                )
            try:
                env_vlen = int(raw_env_vlen)
            except ValueError:
                parser.error(
                    f"FROST_LINUX_VLEN must be one of {SUPPORTED_VECTOR_VLENS}, "
                    f"got {raw_env_vlen!r}"
                )
            if env_vlen not in SUPPORTED_VECTOR_VLENS:
                parser.error(
                    f"FROST_LINUX_VLEN must be one of {SUPPORTED_VECTOR_VLENS}, "
                    f"got {env_vlen}"
                )
            if linux_vlen is not None and env_vlen != linux_vlen:
                parser.error(
                    f"FROST_LINUX_VLEN={env_vlen} does not match selected VLEN "
                    f"{linux_vlen}"
                )
            linux_vlen = env_vlen

        expected_linux_vector = True if args.board == "x3" else vcu118_vector
        expected_linux_vlen = (
            0 if not expected_linux_vector else linux_vlen or VCU118_DEFAULT_VECTOR_VLEN
        )
    elif args.software_app == "opensbi_smoke":
        linux_vlen = meta_vlen

    if args.software_app in VEC_VLEN_APPS and meta_vlen is not None and vcu118_vector:
        if args.vlen is not None and args.vlen != meta_vlen:
            parser.error(
                f"--vlen {args.vlen} does not match recorded VCU118 bitstream "
                f"VLEN {meta_vlen}"
            )
    app_vlen = (
        (
            meta_vlen
            if (args.vlen is None and vcu118_vector and meta_vlen is not None)
            else args.vlen
        )
        if args.software_app in VEC_VLEN_APPS
        else (None if args.software_app == "linux_boot" else args.vlen)
    )
    try:
        vector_config = resolve_vector_app_config(
            args.software_app,
            args.board,
            vlen=app_vlen,
            vec_advertise=args.vec_advertise,
            vector=vcu118_vector,
        )
        vector_make_vars = vector_app_make_vars(
            args.software_app,
            args.board,
            vlen=app_vlen,
            vec_advertise=args.vec_advertise,
            vector=vcu118_vector,
            environment={**os.environ, **image_switches},
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))

    # The record of the programmed image gives its design and clock, so a
    # scalar build for a connected board reads it before either is settled.
    if args.board == "vcu118" and not (
        vcu118_vector or args.build_only or args.skip_build
    ):
        selected_target = choose_target()
        check_vcu118_image(selected_target)

    # Settled here: a record read later only checks it.
    if args.rvy_hybrid is None:
        args.rvy_hybrid = DEFAULT_RVY
    rvy_hybrid = args.rvy_hybrid
    if rvy_hybrid and args.software_app in {"ddr_walk", "x3_ecc_capture_order"}:
        parser.error(
            f"{args.software_app} covers all of DDR, and the RVY design's capability "
            "tag table is there; it needs an image built with --no-rvy"
        )

    board_config = BOARD_CONFIG[args.board]
    # A record names the design; without one, FROST_PURECAP=1 builds say it.
    purecap_env = os.environ.get("FROST_PURECAP", "").strip() == "1"
    has_rvy = rvy_hybrid or (purecap_env if purecap_only is None else purecap_only)
    try:
        clock_freq, clock_overridden = board_clock_freq(
            args.board,
            vector=vcu118_vector,
            recorded=recorded_clock,
            rvy_hybrid=rvy_hybrid,
            rvy=has_rvy,
        )
        rated_clock, _ = board_clock_freq(
            args.board, {}, vector=vcu118_vector, rvy_hybrid=rvy_hybrid
        )
    except ValueError as error:
        parser.error(str(error))
    if clock_overridden:
        print(f"CPU clock override: {CPU_CLK_ENV}={clock_freq} Hz")
    elif clock_freq != rated_clock:
        print(f"CPU clock of the recorded bitstream: {clock_freq} Hz")
    coremark_iterations = board_config["coremark_iterations"]
    if args.software_app == "coremark":
        if os.environ.get("COREMARK_SEED_SET", "performance") not in CRCS:
            parser.error("COREMARK_SEED_SET must be performance or validation")
        try:
            coremark_iterations = int(
                os.environ.get("ITERATIONS", str(coremark_iterations))
            )
        except ValueError:
            parser.error("CoreMark ITERATIONS must be an integer")
        if not 0 <= coremark_iterations < 2**31:
            parser.error("CoreMark ITERATIONS must be between 0 and 2147483647")
    # Application aperture checks and Linux's device tree use the board map.
    board_memory: dict[str, int] = {}
    if board_config["has_ddr"]:
        try:
            board_memory["ddr_bytes"] = board_ddr_bytes(args.board)
        except (OSError, ValueError) as error:
            parser.error(str(error))

    tcl_script = SCRIPT_DIR / "load_software.tcl"
    app_dir_name = app_build_directory_name(args.software_app)
    app_dir = PROJECT_ROOT / "sw" / "apps" / app_dir_name

    if not app_dir.exists():
        print(f"Error: Application directory not found: {app_dir}", file=sys.stderr)
        sys.exit(1)

    if args.software_app == "linux_boot":
        try:
            mem_limit = linux_ddr_limit(
                board_memory["ddr_bytes"],
                os.environ.get("FROST_LINUX_MEM_SIZE"),
                rvy_hybrid,
            )
            dtb_options = {
                "board": args.board,
                "vector": expected_linux_vector,
                "vlen": expected_linux_vlen,
                "matrix": MatrixProfile.from_env(
                    image_switches or os.environ,
                    expected_linux_vector,
                    expected_linux_vlen or 256,
                ),
                "clk_hz": clock_freq,
                "mem_limit": mem_limit,
                "rvy_hybrid": rvy_hybrid,
            }
            if args.skip_build or os.environ.get("FROST_LINUX_PREBUILT") == "1":
                prebuilt_txt = app_dir / "sw_ddr.txt"
                if not prebuilt_txt.is_file():
                    parser.error(
                        f"Prebuilt Linux boot requires {prebuilt_txt} (the JTAG DDR image)"
                    )
                for prebuilt_path in (prebuilt_txt, app_dir / "sw_ddr.mem"):
                    if prebuilt_path.is_file():
                        dtb = read_prebuilt_dtb(prebuilt_path, mem_limit)
                        validate_platform_dtb(
                            dtb, **dtb_options, source=f"prebuilt {prebuilt_path}"
                        )
            elif custom_dtb := os.environ.get("FROST_LINUX_DTB", "").strip():
                dtb_path = Path(custom_dtb)
                if not dtb_path.is_file():
                    parser.error(f"FROST_LINUX_DTB does not exist: {dtb_path}")
                validate_platform_dtb(
                    dtb_path.read_bytes(),
                    **dtb_options,
                    source=f"FROST_LINUX_DTB ({dtb_path})",
                )
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if not args.skip_build and os.environ.get("FROST_LINUX_PREBUILT") != "1":
            _linux_boot_preflight()

    # Compile before loading so both images match the selected board.
    if not args.skip_build:
        print(f"Compiling {args.software_app} for {args.board} ({clock_freq} Hz)...")
    if args.software_app == "coremark":
        print(f"  CoreMark iterations: {coremark_iterations}")
    if board_memory:
        print(f"  Board DDR: {board_memory['ddr_bytes'] >> 20} MiB")
    try:
        make_vars = coremark_pro_make_vars(
            args.software_app,
            hardware=True,
            hardware_mode=args.coremark_pro_mode or "performance",
            board=args.board,
        )
    except ValueError as error:
        parser.error(str(error))

    if args.coremark_pro_submission_iters is not None:
        mode = "-v1" if args.coremark_pro_mode == "validation" else "-v0"
        make_vars["COREMARK_PRO_SUBMISSION"] = "1"
        make_vars["COREMARK_PRO_RUN_ARGS"] = (
            f"-c1 -w1 {mode} -i{args.coremark_pro_submission_iters}"
        )
    if args.coremark_pro_parser_gen_ref or args.coremark_pro_parser_size is not None:
        if args.coremark_pro_parser_size is None:
            parser_dataset_args = "-g1"
        else:
            parser_dataset_args = f"-n={args.coremark_pro_parser_size}-g1"
        make_vars["COREMARK_PRO_RUN_ARGS"] += f" -D={parser_dataset_args}"
    if args.coremark_pro_disable_free:
        make_vars["FROST_MALLOC_DISABLE_FREE"] = "1"
    if args.coremark_pro_guard_free:
        make_vars["FROST_MALLOC_GUARD_FREE"] = "1"
    if args.coremark_pro_evict_free:
        make_vars["FROST_MALLOC_EVICT_FREE"] = "1"
    if args.coremark_pro_fence_writes:
        make_vars["FROST_MEMORY_FENCE_WRITES"] = "1"
    if args.coremark_pro_trace:
        make_vars["COREMARK_PRO_TRACE"] = "1"
    if args.software_app in {"linux_boot", "opensbi_smoke"}:
        make_vars.update(image_switches)
    if vector_make_vars:
        make_vars.update(vector_make_vars)
    if is_coremark_pro:
        print(f"  CoreMark-PRO workload: {make_vars['WORKLOAD']}")
        print(f"  CoreMark-PRO hardware args: {make_vars['COREMARK_PRO_RUN_ARGS']}")
        if args.coremark_pro_disable_free:
            print("  CoreMark-PRO diagnostic: free() disabled")
        if args.coremark_pro_guard_free:
            print("  CoreMark-PRO diagnostic: invalid frees guarded")
        if args.coremark_pro_evict_free:
            print("  CoreMark-PRO diagnostic: freed heap blocks evict L0")
        if args.coremark_pro_fence_writes:
            print("  CoreMark-PRO diagnostic: libc writes are fenced")
        if (
            args.coremark_pro_parser_gen_ref
            or args.coremark_pro_parser_size is not None
        ):
            if args.coremark_pro_parser_size is None:
                print("  CoreMark-PRO diagnostic: parser prints generated reference")
            else:
                print(
                    "  CoreMark-PRO diagnostic: parser prints generated "
                    f"reference for {args.coremark_pro_parser_size} byte XML"
                )
        if make_vars.get("COREMARK_PRO_OFFICIAL") == "1":
            print("  CoreMark-PRO mode: full hardware workload")
        if args.coremark_pro_mode == "performance":
            print("  CoreMark-PRO run type: performance sample (-v0)")
        elif args.coremark_pro_mode == "validation":
            print("  CoreMark-PRO run type: validation (-v1)")
    if vector_config is not None:
        print(f"  Vector length (VEC_VLEN): {vector_config[0]}")
        if vector_config[1] is not None:
            print(f"  Vector advertisement (VEC_ADVERTISE): {int(vector_config[1])}")
    compile_vector: dict[str, bool] = {"vector": True} if vcu118_vector else {}
    compile_vlen: dict[str, int] = {} if linux_vlen is None else {"vlen": linux_vlen}
    compile_rvy: dict[str, bool] = {"rvy_hybrid": True} if rvy_hybrid else {}
    # A purecap build for a design not known to lack RVY is for the
    # purecap-only design.
    purecap_build = os.environ.get("FROST_PURECAP", "").strip() == "1"
    if purecap_only or (purecap_only is None and not rvy_hybrid and purecap_build):
        compile_rvy = {"purecap_only": True}
    if not args.skip_build and not compile_app_for_board(
        args.software_app,
        app_dir,
        clock_freq,
        coremark_iterations,
        make_vars,
        mem_config=mem_config,
        debug=args.debug,
        **board_memory,
        board=args.board,
        **compile_vector,
        **compile_vlen,
        **compile_rvy,
    ):
        print(f"Error: Failed to compile {args.software_app}", file=sys.stderr)
        sys.exit(1)

    # The stamp of a purecap image puts it on a design with a tag table.
    build_config = _read_build_config(app_dir)
    tag_table = rvy_hybrid or bool(purecap_only) or is_purecap_build(build_config)

    descriptor = None
    # Validate the images and build settings of debuggable applications for
    # --debug, --skip-build, and --build-only, and on every hello_world and
    # debug_target load. Other plain loads skip the check.
    if args.software_app in DEBUG_APPS and (
        args.debug
        or args.skip_build
        or args.build_only
        or args.software_app in {"hello_world", "debug_target"}
    ):
        try:
            descriptor = validate_prebuilt_app(
                app_dir,
                clock_freq,
                "bram" if mem_config is None else mem_config,
                args.debug or os.environ.get("FROST_DEBUG") == "1",
                app_name=args.software_app,
                make_vars=make_vars,
                coremark_iterations=coremark_iterations,
                **board_memory,
                **({"tag_table": True} if tag_table else {}),
            )
            if (
                args.expected_build_config_sha256 is not None
                and descriptor["buildConfigSha256"]
                != args.expected_build_config_sha256.lower()
            ):
                raise ValueError(
                    "prebuilt Make configuration changed since build-only; rebuild and select its matching ELF"
                )
        except (ValueError, OSError) as error:
            parser.error(str(error))
    if args.build_only:
        if args.debug:
            print("FROST_DEBUG_BUILD=" + json.dumps(descriptor, sort_keys=True))
        if descriptor and "buildConfigSha256" in descriptor:
            print(f"FROST_BUILD_CONFIG_SHA256={descriptor['buildConfigSha256']}")
        if descriptor and "elf" in descriptor:
            print(f"FROST_ELF={descriptor['elf']}")
        print("FROST_BUILD_COMPLETE")
        return

    if selected_target is None:
        selected_target = choose_target()
        if args.board == "vcu118":
            check_vcu118_image(selected_target)

    # The recorded design is known by now: an image built for another one is
    # refused. A build made here is right for a hybrid design and one without
    # RVY, but not every app has a purecap build.
    purecap_image = is_purecap_build(build_config)
    if args.software_app in DEBUG_APPS and (
        args.skip_build or purecap_only or purecap_image
    ):
        error = image_design_error(
            app_dir, build_config, rvy_hybrid=rvy_hybrid, purecap_only=purecap_only
        )
        if error is not None:
            parser.error(error)
    tag_table = rvy_hybrid or bool(purecap_only) or purecap_image

    # Vivado options must precede -tclargs or Tcl receives them as arguments.
    vivado_command = [
        args.vivado_path,
        "-mode",
        "batch",
        "-nojournal",
        "-nolog",
        "-source",
        str(tcl_script),
        "-tclargs",
        str(PROJECT_ROOT),
        args.software_app,
        selected_target,
        args.remote_host or "",
        "1" if BOARD_CONFIG[args.board]["has_ddr"] else "0",
        args.hw_server_url or "",
        args.board,
        # "" leaves the script with nothing to check: a plain image for a
        # design recorded without capabilities loads as on any such design.
        "1" if tag_table else "" if recorded_rvy is False else "0",
    ]
    run_vivado(vivado_command)


if __name__ == "__main__":
    main()
