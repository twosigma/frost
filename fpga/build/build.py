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

"""Build FPGA bitstreams through checkpointed Vivado stages.

Stages run in order: synth, opt, place, post-place phys-opt, route, post-route
phys-opt, second route, post-second-route phys-opt, bitstream. Closing timing
at route, post-route phys-opt, or second route promotes that output to
final.dcp and skips to the bitstream; the last phys-opt stage always writes
final.dcp for diagnosis. Image generation requires fresh sign-off.

Full-rate X3 placement compares local guidance with a placer sweep. Candidates
must pass timing and congestion checks; quick-route probes rank the survivors
by congestion warning, WNS, then TNS. Placement and route sweeps are scored at
zero added setup uncertainty. Later stages use checkpoint sidecars to
verify that their inputs descend from the qualified placement.

Run natively; see ``fpga/README.md`` and ``--help`` for commands and tuning.
"""

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sw" / "apps"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_reports import (  # noqa: E402
    FP_SWITCHES,
    GTY_RX_EQ_DEFAULT,
    GTY_RX_EQ_ENV,
    GTY_RX_EQ_MODES,
    MUL_LANES_DEFAULT,
    MUL_LANES_ENV,
    STEP_REPORT_PREFIX,
    X3_BASE_CLOCK,
    X3_NETLIST_CONFIG_NAME,
    X3_NETLIST_SCHEMA,
    TimingSummary,
    parse_timing,
    timing_group_passes as setup_timing_met,
    timing_met,
    is_reference_x3_netlist,
    read_x3_netlist_config,
    record_reports,
    require_fp_switches,
    require_gty_rx_eq,
    selected_fp_switches,
    selected_gty_rx_eq,
)
from riscv_toolchain import default_riscv_prefix  # noqa: E402
from vcu118_metadata import (  # noqa: E402
    DEFAULT_RVY,
    VCU118_CPU_CLOCK_HZ_CHOICES,
    VCU118_MEMORY_LINK_STAGES,
    VCU118_NETLIST_CONFIG_NAME,
    VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ,
    VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES,
    VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ,
    VCU118_SCALAR_CLOCK_FREQ,
    VCU118_SPLIT_MIN_LINK_STAGES,
    VCU118_VECTOR_CLOCK_FREQ,
    read_vcu118_netlist_config,
    write_vcu118_bitstream_metadata,
    write_vcu118_netlist_config,
)


# Configuration

# Board geometry comes from the checked-in build scripts, independent of
# where a build's work directory or resumed checkpoint is stored.
BOARD_DESIGN_DIR = Path(__file__).resolve().parent
X3_DEBUG_ILA_OPTION = "--debug-ila"

# Limit concurrent Vivado processes to bound memory use (about 8 GB per worker).
# This is separate from each process's thread count.
DEFAULT_MAX_JOBS = 12
VIVADO_EXIT_GRACE_S = 120.0
VIVADO_POLL_S = 5.0

# X3 defaults to AlternateRoutability to limit MUXF7/MUXF8 routing congestion.
BOARD_CONFIG = {
    "x3": {
        "clock_freq": X3_BASE_CLOCK,
        "is_ultrascale": True,
        "synth_directive": "AlternateRoutability",
    },
    "vcu118": {
        "clock_freq": VCU118_SCALAR_CLOCK_FREQ,
        "is_ultrascale": True,
        "synth_directive": "AlternateRoutability",
    },
}

# Boards whose synthesis flow instantiates a NIC GTY IP core (matches
# board_build_configs has_gty in build_step.tcl).
BOARD_HAS_GTY: dict[str, bool] = {
    "x3": True,
    "vcu118": True,
}


def board_has_gty(board_name: str) -> bool:
    """Return whether synthesis for ``board_name`` generates a NIC GTY IP core."""
    return bool(BOARD_HAS_GTY.get(board_name, False))


def require_board_gty_rx_eq(
    work: Path, board_name: str, selected: str | None = None
) -> str | None:
    """Verify the checkpoint's GTY RX equalization mode when the board uses GTY."""
    if not board_has_gty(board_name):
        return None
    expected = selected if selected is not None else selected_gty_rx_eq(os.environ)
    if board_name == "x3":
        config = read_x3_netlist_config(work)
    elif board_name == "vcu118":
        config = require_vcu118_config(work)
    else:
        raise ValueError(f"unsupported GTY board {board_name!r}")
    return require_gty_rx_eq(config, expected)


# VCU118 vector build, the RVY default (misa.V advertised, SLR1 vector pblock;
# default VLEN 256).
VCU118_VECTOR_ROUTE_DIRECTIVE = "AggressiveExplore"
# Vector length of the VCU118 vector build unless --vlen selects another.
VCU118_VECTOR_VLEN = 256
VECTOR_VLENS = (128, 256, 512)


def board_ddr_capacity_log2_bytes(design: Path) -> int:
    """Derive the CPU's raw DDR aperture from the board's AXI address map."""
    match = re.search(
        r"-range\s+(0x[0-9A-Fa-f]+)[\s\\]+"
        r"-target_address_space\s+\[get_bd_addr_spaces\s+S00_AXI\]",
        design.read_text(),
    )
    if match is None:
        raise ValueError(f"{design} assigns the CPU port no DDR range")
    capacity_bytes = int(match.group(1), 16)
    if (
        capacity_bytes < 1 << 30
        or capacity_bytes > 1 << 37
        or (capacity_bytes & (capacity_bytes - 1))
    ):
        raise ValueError(f"{design} must map a power-of-two 1-128 GiB DDR range")
    return capacity_bytes.bit_length() - 1


# Legal directives for each implementation step.
SYNTH_DIRECTIVES = [
    "Default",
    "PerformanceOptimized",
    "AreaOptimized_high",
    "AreaOptimized_medium",
    "AlternateRoutability",
    "AreaMapLargeShiftRegToBRAM",
    "AreaMultThresholdDSP",
    "FewerCarryChains",
    "LogicCompaction",
]

OPT_DIRECTIVES = [
    "Default",
    "Explore",
    "ExploreArea",
    "ExploreWithRemap",
    "ExploreSequentialArea",
    "AddRemap",
    "NoBramPowerOpt",
    "RuntimeOptimized",
]

PLACER_DIRECTIVES = [
    "Default",
    "Explore",
    "ExtraNetDelay_high",
    "ExtraNetDelay_low",
    "ExtraPostPlacementOpt",
    "ExtraTimingOpt",
    "AltSpreadLogic_high",
    "AltSpreadLogic_low",
    "AltSpreadLogic_medium",
    "EarlyBlockPlacement",
    "WLDrivenBlockPlacement",
]

# AltSpreadLogic spreads the X3 core's integer-RS congestion hotspot.
X3_PLACER_SWEEP_DIRECTIVES = [
    "ExtraNetDelay_high",
    "ExtraPostPlacementOpt",
    "AltSpreadLogic_high",
    "AltSpreadLogic_medium",
]

# Vivado has no placer seed option. Vary added setup uncertainty in 50 ps steps
# to generate placements and ease packing. Score at zero added uncertainty.
X3_PLACE_BASELINE_UNCERTAINTY_NS = 0.5
X3_PLACE_REPORT_UNCERTAINTY_NS = 0.0
# A placement qualifies when every path's setup slack prints as -0.201 ns or
# better. x3_post_place_gate.tcl searches for slack below -0.2015 ns, which
# prints as -0.202 or worse.
X3_POST_PLACE_GATE_NS = Decimal("-0.201")
# Vivado's native queries have more precision than its three-decimal reports.
# Allow half a printed digit for rounding, but reject a different printed value.
X3_GATE_DISPLAY_TOLERANCE_NS = Decimal("0.0005")
# Gate validation uses the MMCM fallback's 3.333 ns reference and divide recipe.
# Full- and half-rate GTY clocks are compared within the reporting tolerance.
X3_CPU_PERIOD_NS = Decimal("3.333") * 8 * 4 / Decimal("34.375")
X3_PLACE_SEED_UNCERTAINTY_REDUCTION_NS = 0.050
X3_PLACE_DEFAULT_SETUP_UNCERTAINTY_COUNT = 6
X3_PLACE_MAX_SETUP_UNCERTAINTY_COUNT = int(
    round(X3_PLACE_BASELINE_UNCERTAINTY_NS / X3_PLACE_SEED_UNCERTAINTY_REDUCTION_NS)
)
# Synthesis-time netlist options recorded beside the checkpoints they produced.
# The off-grid seed competes under the same veto, probe, and rescoring
# rules as grid seeds.
X3_PLACE_EXTRA_SEED_CANDIDATES = (("ExtraPostPlacementOpt", 0.425),)

# Add integer-RS bloat variants only when their controls are in the grid.
# Either bloat environment variable overrides all candidates; an empty factor
# disables bloat.
X3_PLACE_INT_RS_BLOAT_CANDIDATES = (
    ("ExtraNetDelay_high", 0.350),
    ("ExtraPostPlacementOpt", 0.450),
)
X3_PLACE_INT_RS_BLOAT_FACTOR = "LOW"
X3_PLACE_INT_RS_BLOAT_CELLS = "*u_tomasulo/u_int_rs"
# Target memory source-2 capture logic where it shares integer-RS congestion.
X3_GUIDED_PLACE_BLOAT_CELLS = "*u_tomasulo/u_int_rs *u_tomasulo/u_mem_rs/rs_src2_value*"
X3_GUIDED_PLACE_BLOAT_MATCHES = (1, None)


@dataclass(frozen=True)
class DirectiveSweepCandidate:
    """One placement recipe with optional cell bloat."""

    directive: str
    setup_uncertainty_ns: float | None = None
    cell_bloat_factor: str | None = None
    cell_bloat_cells: str | None = None

    @property
    def label(self) -> str:
        """Return a distinct work-directory label for each automatic recipe."""
        label = self.directive
        if self.setup_uncertainty_ns is not None:
            label += f"_u{self.setup_uncertainty_ns:.3f}"
        if self.cell_bloat_factor is not None:
            label += f"_bloat{self.cell_bloat_factor}_intRS"
        return label

    def environment(self, inherited: Mapping[str, str]) -> dict[str, str]:
        """Copy environment settings without leaking a variant into controls."""
        environment = dict(inherited)
        # Production candidates must not inherit diagnostic helper switches.
        environment.pop("FROST_PLACE_FLUSH_INCREMENTAL", None)
        environment.pop("FROST_X3_PD_TARGET_PIN_SWAPS", None)
        if self.setup_uncertainty_ns is not None:
            environment["FROST_PLACE_SETUP_UNCERTAINTY"] = (
                f"{self.setup_uncertainty_ns:.3f}"
            )
        if self.cell_bloat_factor is not None:
            if self.cell_bloat_cells is None:
                raise ValueError("a cell-bloat variant requires an explicit target")
            environment["FROST_PLACE_CELL_BLOAT"] = self.cell_bloat_factor
            environment["FROST_PLACE_CELL_BLOAT_CELLS"] = self.cell_bloat_cells
        return environment


# Congestion level 5+ makes the router sacrifice timing for completion, so the
# selector rejects those seeds and probes the leading passing survivors.
# Environment overrides:
#   FROST_PLACE_CONGESTION_VETO_LEVEL  (default 5)
#   FROST_PLACE_QUICK_ROUTE_COUNT      (default 3; zero explicitly disables
#                                       probes and ranks by post-place WNS)
X3_PLACE_CONGESTION_VETO_LEVEL_DEFAULT = 5
X3_PLACE_QUICK_ROUTE_COUNT_DEFAULT = 3


def make_x3_place_setup_uncertainties_ns(count: int) -> list[float]:
    """Return ``count`` 50 ps-spaced placer uncertainties from the baseline."""
    if not 1 <= count <= X3_PLACE_MAX_SETUP_UNCERTAINTY_COUNT:
        raise ValueError(
            f"x3 placer uncertainty count must be between 1 and "
            f"{X3_PLACE_MAX_SETUP_UNCERTAINTY_COUNT}"
        )
    return [
        round(
            X3_PLACE_BASELINE_UNCERTAINTY_NS
            - seed_index * X3_PLACE_SEED_UNCERTAINTY_REDUCTION_NS,
            3,
        )
        for seed_index in range(count)
    ]


def make_x3_place_sweep_candidates(
    directives: list[str],
    setup_uncertainties_ns: list[float],
    environment: Mapping[str, str],
    include_extra_seeds: bool = True,
) -> list[DirectiveSweepCandidate]:
    """Return the control grid plus the off-grid seed and eligible bloat variants.

    With ``include_extra_seeds`` false (divided-clock builds), return the grid
    exactly as requested.
    """
    candidates = [
        DirectiveSweepCandidate(directive, uncertainty)
        for directive in directives
        for uncertainty in setup_uncertainties_ns
    ]
    if not include_extra_seeds:
        return candidates
    for directive, uncertainty in X3_PLACE_EXTRA_SEED_CANDIDATES:
        if not any(
            candidate.directive == directive
            and candidate.setup_uncertainty_ns is not None
            and abs(candidate.setup_uncertainty_ns - uncertainty) < 1.0e-9
            for candidate in candidates
        ):
            candidates.append(DirectiveSweepCandidate(directive, uncertainty))

    # Presence disables automatic variants, even with an empty or absent factor.
    manual_bloat = any(
        name in environment
        for name in ("FROST_PLACE_CELL_BLOAT", "FROST_PLACE_CELL_BLOAT_CELLS")
    )
    if not manual_bloat:
        for directive, uncertainty in X3_PLACE_INT_RS_BLOAT_CANDIDATES:
            if directive in directives and any(
                abs(grid_uncertainty - uncertainty) < 1.0e-9
                for grid_uncertainty in setup_uncertainties_ns
            ):
                candidates.append(
                    DirectiveSweepCandidate(
                        directive,
                        uncertainty,
                        X3_PLACE_INT_RS_BLOAT_FACTOR,
                        X3_PLACE_INT_RS_BLOAT_CELLS,
                    )
                )
    return candidates


ROUTER_DIRECTIVES = [
    "Default",
    "Explore",
    "AggressiveExplore",
    "NoTimingRelaxation",
    "MoreGlobalIterations",
    "HigherDelayCost",
    "AdvancedSkewModeling",
    "RuntimeOptimized",
]

ULTRASCALE_ROUTER_DIRECTIVES = [
    "AlternateCLBRouting",
]

ALL_ROUTER_DIRECTIVES = ROUTER_DIRECTIVES + ULTRASCALE_ROUTER_DIRECTIVES

# Default full-rate sweep. Other directives can be requested explicitly;
# divided-clock builds default to RuntimeOptimized.
ROUTER_SWEEP_DIRECTIVES = [
    "Explore",
    "AggressiveExplore",
    "NoTimingRelaxation",
    "AlternateCLBRouting",
]


def resolve_x3_route_sweep_directives(requested: list[str] | None) -> list[str]:
    """Return the default x3 sweep or unique explicitly requested legal directives."""
    if not requested:
        return list(ROUTER_SWEEP_DIRECTIVES)
    unique: list[str] = []
    for directive in requested:
        if directive not in ALL_ROUTER_DIRECTIVES:
            raise ValueError(f"unknown router directive: {directive}")
        if directive not in unique:
            unique.append(directive)
    return unique


X3_FUNCTIONAL_PLACE_DIRECTIVE = "RuntimeOptimized"
X3_FUNCTIONAL_ROUTE_DIRECTIVE = "RuntimeOptimized"
CPU_CLOCK_DIV_CHOICES = (1, 2, 3, 4)

# The VCU118 CPU clock is a setting of the board MMCM (vcu118_clock.sv, the
# board top's CPU_CLK_HZ generic), selected with --cpu-clock-hz. The scalar
# build is rated at 200 MHz and takes VCU118_CPU_CLOCK_HZ_CHOICES. The vector
# build's clock is VCU118_VECTOR_CLOCK_FREQ, the only one it has without RVY;
# with RVY it takes VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES, some of them faster
# (both lists are in vcu118_metadata.py). The X3 defaults to CPU clock divider
# 1 with or without RVY. The VCU118 selects its default clock from the RVY and
# vector settings.
# build.py exports a
# clock other than the build's rated one as FROST_VCU118_CPU_CLK_HZ, which
# build_step.tcl passes to synthesis as CPU_CLK_HZ and vcu118_ddr_bd.tcl gives
# the block design's CPU clock port; at the rated clock the variable is unset
# and neither step changes. The netlist record keeps the clock, and a build that
# starts from a checkpoint takes it from there.
VCU118_CPU_CLOCK_ENV = "FROST_VCU118_CPU_CLK_HZ"


def resolve_design_defaults(args: argparse.Namespace) -> None:
    """Fill the design options the command line leaves open.

    The default design has RVY with Zyhybrid and the vector unit. The X3
    defaults to CPU clock divider 1 with or without RVY. The VCU118 selects its
    default clock from the RVY and vector settings. --no-rvy alone restores the design without
    RVY and its defaults: the rated clock and, on the VCU118, no vector unit.
    """
    if args.rvy is None:
        args.rvy = DEFAULT_RVY
    if args.rvy_hybrid is None:
        args.rvy_hybrid = args.rvy
    if args.vector is None and args.board_name == "vcu118":
        args.vector = args.rvy
    if args.cpu_clock_hz is None and args.rvy and args.board_name == "vcu118":
        args.cpu_clock_hz = (
            VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ
            if args.vector
            else VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ
        )


def resolve_vcu118_cpu_clock(
    requested: int | None,
    rated: int,
    environment: Mapping[str, str],
    choices: Sequence[int] = VCU118_CPU_CLOCK_HZ_CHOICES,
) -> int:
    """Return the VCU118 CPU clock for ``--cpu-clock-hz``.

    ``requested`` is the option (None: the rated clock, the scalar build's
    200 MHz or the vector build's clock) and ``choices`` the clocks the design
    can be built for. An inherited
    FROST_VCU118_CPU_CLK_HZ that names a different clock is refused, not
    overridden, because it names a different netlist.
    """
    clock = rated if requested is None else requested
    if clock != rated and clock not in choices:
        raise ValueError(f"unsupported VCU118 CPU clock: {clock} Hz")
    inherited = environment.get(VCU118_CPU_CLOCK_ENV, "")
    if inherited and inherited != str(clock):
        raise ValueError(
            f"{VCU118_CPU_CLOCK_ENV}={inherited} in the environment conflicts with "
            f"a {clock} Hz build; unset it or pass --cpu-clock-hz {inherited}"
        )
    return clock


@dataclass(frozen=True)
class FunctionalBuildPolicy:
    """Flow settings for a divided-clock functional build."""

    cpu_clock_div: int
    clock_freq: int
    place_directives: list[str]
    place_uncertainty_count: int
    include_extra_seeds: bool
    quick_route_count: int | None  # None: leave the environment's choice alone
    route_directives: list[str]
    update_readme: bool
    # Profiling counters in the netlist (the board top's PERF_COUNTERS generic).
    perf_counters: bool


def resolve_functional_build_policy(
    cpu_clock_div: int,
    base_clock_freq: int,
    place_directives: list[str],
    place_uncertainty_count: int,
    placer_sweep_overridden: bool,
    route_directives: list[str],
    route_sweep_overridden: bool,
    perf_counters: bool | None = None,
) -> FunctionalBuildPolicy:
    """Return the flow settings for ``--cpu-clock-div``.

    A divider of 1 keeps every setting as resolved by the caller. A larger
    divider builds for the board clock divided by N. An explicit
    ``--directives`` or ``--num-uncertainties`` keeps the requested placer
    grid and an explicit ``--route-directives`` keeps the requested router
    list; otherwise placement and routing each run once with RuntimeOptimized.

    ``perf_counters`` is ``--perf-counters``/``--no-perf-counters``; ``None``
    leaves the counters out, whatever the divider.
    """
    if cpu_clock_div not in CPU_CLOCK_DIV_CHOICES:
        raise ValueError(f"unsupported CPU clock divider: {cpu_clock_div}")
    include_counters = bool(perf_counters)
    if cpu_clock_div == 1:
        return FunctionalBuildPolicy(
            1,
            base_clock_freq,
            list(place_directives),
            place_uncertainty_count,
            True,
            None,
            list(route_directives),
            True,
            include_counters,
        )
    return FunctionalBuildPolicy(
        cpu_clock_div,
        base_clock_freq // cpu_clock_div,
        list(place_directives)
        if placer_sweep_overridden
        else [X3_FUNCTIONAL_PLACE_DIRECTIVE],
        place_uncertainty_count if placer_sweep_overridden else 1,
        False,
        0,
        list(route_directives)
        if route_sweep_overridden
        else [X3_FUNCTIONAL_ROUTE_DIRECTIVE],
        False,
        include_counters,
    )


PHYS_OPT_DIRECTIVES = [
    "Default",
    "Explore",
    "ExploreWithHoldFix",
    "AggressiveExplore",
    "AlternateReplication",
    "AggressiveFanoutOpt",
    "AlternateFlowWithRetiming",
    "RuntimeOptimized",
    "ExploreWithAggressiveHoldFix",
]

STEPS = [
    "synth",
    "opt",
    "place",
    "post_place_physopt",
    "route",
    "post_route_physopt",
    "second_route",
    "post_second_route_physopt",
]

# Required input checkpoint by step.
STEP_REQUIRES_CHECKPOINT = {
    "synth": None,
    "opt": "post_synth.dcp",
    "place": "post_opt.dcp",
    "post_place_physopt": "post_place.dcp",
    "route": "post_place_physopt.dcp",
    "post_route_physopt": "post_route.dcp",
    "second_route": "post_route_physopt.dcp",
    "post_second_route_physopt": "post_second_route.dcp",
}

# Output checkpoints; only the last stage produces final.dcp unconditionally.
STEP_PRODUCES_CHECKPOINT = {
    "synth": "post_synth.dcp",
    "opt": "post_opt.dcp",
    "place": "post_place.dcp",
    "post_place_physopt": "post_place_physopt.dcp",
    "route": "post_route.dcp",
    "post_route_physopt": "post_route_physopt.dcp",
    "second_route": "post_second_route.dcp",
    "post_second_route_physopt": "final.dcp",
}

# Prefix emitted by build_step.tcl.
_TCL_REPORT_PREFIX = {
    "synth": "post_synth",
    "opt": "post_opt",
    "place": "post_place",
    "post_place_physopt": "phys_opt",
    "route": "post_route",
    "post_route_physopt": "phys_opt",
    "second_route": "post_second_route",
    "post_second_route_physopt": "phys_opt",
}

# Closure in these steps promotes ``final.*`` and skips to bitstream. The last
# stage always writes final output; post-place phys-opt does not promote final.
FINAL_ELIGIBLE_STEPS = {"route", "post_route_physopt", "second_route"}


# Utilities


@dataclass
class VivadoExitWatch:
    """Observe one running launcher without blocking any other workers."""

    exited_since: float | None = None
    saw_session_alive: bool = False

    def check(
        self,
        process: subprocess.Popen[bytes],
        log_path: Path,
        stale_log: str | None = None,
    ) -> int | None:
        """Reap an orphaned launcher after the same grace period in every workflow."""
        session_alive = _vivado_session_is_alive(process, log_path)
        if session_alive is True:
            self.saw_session_alive = True
            self.exited_since = None
            return None
        text = ""
        try:
            text = log_path.read_text(errors="replace")
        except OSError:
            if not (self.saw_session_alive and session_alive is False):
                return None
        parent_exited = self.saw_session_alive and session_alive is False
        log_exited = (
            bool(text) and text != stale_log and vivado_log_ends_with_exit(text)
        )
        if not parent_exited and not log_exited:
            # Vivado rewrites the log at start-up, so a marker left by an earlier
            # step must not count towards this step's grace period.
            self.exited_since = None
            return None
        if self.exited_since is None:
            self.exited_since = time.monotonic()
        elif time.monotonic() - self.exited_since > VIVADO_EXIT_GRACE_S:
            print(
                f"  Vivado finished but its launcher did not exit within "
                f"{VIVADO_EXIT_GRACE_S:.0f} s; terminating it"
            )
            if _has_process_groups():
                # Vivado itself has exited. The launcher has not been reaped, so
                # its group id is still its own: end the whole group at once,
                # including a descendant that would outlive it or ignore SIGTERM.
                _signal_launcher(process, kill=True)
            else:
                _signal_launcher(process, kill=False)
                try:
                    process.wait(timeout=10.0)
                except subprocess.TimeoutExpired:
                    _signal_launcher(process, kill=True)
            process.wait()
            return 0 if text != stale_log and vivado_log_succeeded(text) else 1
        return None


@dataclass
class DirectiveSweepRun:
    """Runtime state for one Vivado directive sweep subprocess."""

    directive: str
    label: str
    work_dir: Path
    stdout_path: Path
    process: subprocess.Popen[bytes] | None = None
    stdout_handle: TextIO | None = None
    start_time: float | None = None
    returncode: int | None = None
    elapsed_s: float | None = None
    setup_uncertainty_ns: float | None = None
    wns: float | None = None
    tns: float | None = None
    failing_endpoints: int | None = None
    closed: bool = False
    total_endpoints: int | None = None
    launch_error: str | None = None
    watch: VivadoExitWatch = field(default_factory=VivadoExitWatch)
    # X3 placement ranking fields.
    timing_gate_passed: bool | None = None
    congestion_level: int | None = None
    congestion_vetoed: bool = False
    quick_route_wns: float | None = None
    quick_route_tns: float | None = None
    quick_route_warning: bool = False
    quick_route_returncode: int | None = None
    quick_route_elapsed_s: float | None = None
    quick_route_error: str | None = None
    # Per-candidate pre-place physical settings.
    cell_bloat_factor: str | None = None
    cell_bloat_cells: str | None = None


# report_design_analysis congestion-table row, e.g.:
# | East | Short | 5 | (CLEL_R_X21Y402,CLEL_L_X37Y433) | ...
_CONGESTION_ROW_RE = re.compile(
    r"^\|\s*(?:North|South|East|West)\s*\|\s*\S+\s*\|\s*(\d+)\s*\|", re.MULTILINE
)

# A completed quick-route probe carrying this warning ranks behind warning-free
# probes. It can still close timing with the full flow's phys-opt and routing.
_ROUTER_CONGESTION_WARNING = "Congestion is preventing the router from routing all nets"


def extract_max_congestion_level(congestion_rpt_path: Path) -> int | None:
    """Return the worst reported congestion window level.

    Parses report_design_analysis -congestion output. Zero is an internal
    sentinel for an explicit report of no windows, not a measured level.
    The default report threshold is 5, so smaller windows remain unmeasured.
    Returns None if the report is missing, unreadable, or unrecognized.
    """
    if not congestion_rpt_path.exists():
        return None
    try:
        content = congestion_rpt_path.read_text()
    except OSError:
        return None
    levels = [int(m.group(1)) for m in _CONGESTION_ROW_RE.finditer(content)]
    if levels:
        return max(levels)
    clear = re.search(r"No congestion windows are found above level (\d+)", content)
    if (
        "Placer Final Level Congestion Reporting" in content
        and clear
        and int(clear[1]) <= 5
    ):
        return 0
    return None


def quick_route_log_has_congestion_warning(log_path: Path) -> bool:
    """Report whether the quick-route Vivado log shows router capitulation.

    The router prints this warning when congestion forces it to prioritize
    completing all nets over timing optimization.
    """
    if not log_path.exists():
        return False
    try:
        return _ROUTER_CONGESTION_WARNING in log_path.read_text(errors="replace")
    except OSError:
        return False


def x3_place_cell_bloat_override_is_valid(
    log_path: Path,
    expected_factor: str,
    expected_cells: str,
    expected_matches: tuple[int | None, ...] | None = None,
) -> bool:
    """Require every requested bloat scope and its expected match count.

    Hierarchies default to exactly one match. An explicit ``None`` count
    permits a nonempty leaf-cell group whose size can change during placement.
    """
    try:
        content = log_path.read_text(errors="replace")
    except OSError:
        return False
    matches = re.findall(
        r"^Set CELL_BLOAT_FACTOR (LOW|MEDIUM|HIGH) on (\d+) cell\(s\) "
        r"matching '([^']+)'$",
        content,
        re.MULTILINE,
    )
    patterns = expected_cells.split()
    counts = expected_matches if expected_matches is not None else (1,) * len(patterns)
    return (
        bool(patterns)
        and len(matches) == len(patterns) == len(counts)
        and all(
            factor == expected_factor
            and pattern == expected_pattern
            and int(count) > 0
            and (expected_count is None or int(count) == expected_count)
            for (factor, count, pattern), expected_pattern, expected_count in zip(
                matches, patterns, counts
            )
        )
    )


# Scalar overlay image names emitted by the program image generator.
IMEM_SCALAR_REPLICA_NAMES = (
    "is_compressed_lo",
    "is_compressed_hi",
    "even_local_pair_valid",
    "pairable_native_lo",
    "pairable_compressed_hi",
    "pairable_native_hi",
    "slot2_start_valid_lo",
)
# Obsolete IMEM init images, deleted from reused build directories.
IMEM_OBSOLETE_INIT_IMAGE_NAMES = (
    "sw_imem_even_pc_compressed.mem",
    "sw_imem_odd_pc_compressed.mem",
    "sw_imem_even_compressed_hi.mem",
    "sw_imem_odd_compressed_hi.mem",
    "sw_imem_even_pc_metadata.mem",
    "sw_imem_odd_pc_metadata.mem",
    "sw_imem_even_pc_metadata_bit2.mem",
    "sw_imem_odd_pc_metadata_bit2.mem",
    "sw_imem_even_pc_metadata_bit3.mem",
    "sw_imem_odd_pc_metadata_bit3.mem",
)


def extract_timing_from_report(timing_rpt_path: Path) -> TimingSummary:
    """Read the whole-design row, keeping missing data distinct from zero."""
    if not timing_rpt_path.is_file():
        return {}
    return parse_timing(timing_rpt_path.read_text())


# The program that initialises the BRAM (the boot ROM on vcu118, hello_world
# on x3) is built for the design it runs on. A purecap-only design (--rvy
# --no-rvy-hybrid) takes the purecap build (FROST_PURECAP=1,
# sw/common/purecap.mk): its reset PCC and trap vectors are capabilities, and an
# integer program faults at its first jump. A Zyhybrid design (--rvy-hybrid,
# the RVY default) leaves reset in Integer Pointer Mode and runs the integer
# build, with the RV64Y predecode images of its instruction memory (below). A
# design without RVY has no capability instructions and takes the integer
# build.
BRAM_PROGRAM_BUILDS = ("integer", "purecap")
# The RVY LLVM that builds purecap programs: FROST_RVY_LLVM names its install
# prefix (sw/apps/compile_app.py).
RVY_LLVM_VARIABLE = "FROST_RVY_LLVM"


def resolve_bram_program_build(
    rvy: bool,
    requested: str | None,
    environment: Mapping[str, str],
    hybrid: bool = False,
) -> str:
    """Return the BRAM program's build for a design, "integer" or "purecap".

    ``rvy`` is ``--rvy``, ``hybrid`` is ``--rvy-hybrid`` and ``requested`` is
    ``--bram-program`` (None takes the design's build). A request for the
    other build is an error, and so is an inherited FROST_RVY, FROST_PURECAP
    or FROST_RVY_HYBRID that names a different design or program than the
    command line: none of them may change what a build produces. Empty and
    "0" mean off, as in the software makefiles.
    """
    build = "purecap" if rvy and not hybrid else "integer"
    if requested is not None and requested != build:
        if hybrid:
            raise ValueError(
                f"--bram-program {requested} does not match a Zyhybrid design "
                "(--rvy-hybrid), which leaves reset in Integer Pointer Mode and "
                "takes the integer program"
            )
        design = "an RVY design (--rvy)" if rvy else "a design without RVY"
        raise ValueError(
            f"--bram-program {requested} does not match {design}, which runs "
            f"{build} code only; a purecap-only bitstream takes the purecap "
            "program and any other the integer program"
        )
    checks = [
        ("FROST_RVY", rvy, "--rvy"),
        ("FROST_PURECAP", build == "purecap", "--bram-program"),
    ]
    if hybrid or environment.get("FROST_RVY_HYBRID", "") not in ("", "0"):
        checks.append(("FROST_RVY_HYBRID", hybrid, "--rvy-hybrid"))
    for name, enabled, option in checks:
        inherited = environment.get(name, "")
        if inherited not in ("", "0", "1"):
            raise ValueError(f"{name} must be 0 or 1 (got {inherited!r})")
        if (inherited == "1") != enabled and inherited != "":
            raise ValueError(
                f"{name}={inherited} in the environment conflicts with the "
                f"command line, which selects {name}={int(enabled)}; unset it "
                f"or change {option}"
            )
    return build


# The generator of the instruction memory's predecode images, and the option
# that makes it expand 16-bit instructions as an RVY design does (RV64Y
# capability mode). common.mk passes the option when FROST_RVY=1.
IMEM_INIT_SCRIPT = "sw/common/generate_imem_predecode_init.py"
IMEM_INIT_RVY_OPTION = "--rvy"


def imem_generator_has_rvy_mode(project_root: Path) -> bool:
    """Return whether the predecode image generator can write RV64Y images."""
    try:
        text = (project_root / IMEM_INIT_SCRIPT).read_text()
    except OSError:
        return False
    return f'"{IMEM_INIT_RVY_OPTION}"' in text


def rvy_llvm_prefix(project_root: Path, environment: Mapping[str, str]) -> str | None:
    """Return the RVY LLVM install prefix, or None when there is no compiler."""
    candidate = environment.get(RVY_LLVM_VARIABLE, "")
    if candidate and os.access(Path(candidate) / "bin" / "clang", os.X_OK):
        return candidate
    return None


def compile_hello_world(
    project_root: Path,
    output_dir: Path,
    clock_freq: int,
    app_name: str = "hello_world",
) -> bool:
    """Compile initial BRAM application (hello_world or bootrom) for synthesis.

    FROST_RVY=1 and FROST_PURECAP=1 in the environment, which main() sets
    together from the design, select the RV64Y predecode images and the RVY
    purecap build of the application; one without the other is refused, but
    for a Zyhybrid design (FROST_RVY_HYBRID=1 as well), which takes the
    integer application with the RV64Y images.
    """
    app_dir = project_root / "sw" / "apps" / app_name

    if not app_dir.exists():
        print(f"Error: Application directory not found: {app_dir}", file=sys.stderr)
        return False

    output_dir = output_dir.resolve()  # Make runs in the app directory.
    output_dir.mkdir(parents=True, exist_ok=True)

    outputs = {
        "EXECUTABLE_ELF_FILE": output_dir / "sw.elf",
        "VERILOG_HEX_FILE": output_dir / "sw.mem",
        "DWORD_HEX_FILE": output_dir / "sw64.mem",
        "RAW_BINARY_FILE": output_dir / "sw.bin",
        "VIVADO_BRAM_FILE": output_dir / "sw.txt",
        "DISASSEMBLY_FILE": output_dir / "sw.S",
        "DDR_HEX_FILE": output_dir / "sw_ddr.mem",
        "DDR_TXT_FILE": output_dir / "sw_ddr.txt",
        "DDR_BINARY_FILE": output_dir / "sw_ddr.bin",
        "BUILD_CONFIG_FILE": output_dir / ".frost-build-config.bin",
        "DEPENDENCY_FILE": output_dir / ".frost-deps.o",
    }
    # Redirect each instruction bank and its scalar LUTRAM overlays as well.
    for parity in ("even", "odd"):
        prefix = f"IMEM_{parity.upper()}"
        for name in ("cold", "frontend_hot"):
            variable = f"{prefix}_{name.upper()}_INIT_FILE"
            outputs[variable] = output_dir / f"sw_imem_{parity}_{name}.mem"
        for name in ("sideband", "compressed", *IMEM_SCALAR_REPLICA_NAMES):
            variable = f"{prefix}_{name.upper()}_FILE"
            outputs[variable] = output_dir / f"sw_imem_{parity}_{name}.mem"

    # Delete obsolete images left in reused build directories, and this build's
    # outputs so the existence check below sees only files this build wrote.
    obsolete_init_outputs = tuple(
        output_dir / name for name in IMEM_OBSOLETE_INIT_IMAGE_NAMES
    )
    for output_path in (*outputs.values(), *obsolete_init_outputs):
        output_path.unlink(missing_ok=True)

    env = os.environ.copy()
    if "RISCV_PREFIX" not in env:
        env["RISCV_PREFIX"] = default_riscv_prefix(project_root)
    env["FPGA_CPU_CLK_FREQ"] = str(clock_freq)
    # Synthesis initializes only BRAM, even when the board has DDR.
    env["MEM_CONFIG"] = "bram"
    purecap = env.get("FROST_PURECAP") == "1"
    rvy = env.get("FROST_RVY") == "1"
    hybrid = env.get("FROST_RVY_HYBRID") == "1"
    if hybrid and (not rvy or purecap):
        print(
            f"Error: FROST_RVY_HYBRID=1 with FROST_RVY={int(rvy)} and "
            f"FROST_PURECAP={int(purecap)}: a Zyhybrid design takes the integer "
            "program with RV64Y predecode images (FROST_RVY=1, FROST_PURECAP=0)",
            file=sys.stderr,
        )
        return False
    if rvy != purecap and not hybrid:
        print(
            f"Error: FROST_RVY={int(rvy)} with FROST_PURECAP={int(purecap)}: an RVY "
            "design takes the purecap program with RV64Y predecode images, and "
            "any other the integer program with RV64C images",
            file=sys.stderr,
        )
        return False
    # The makefile reads both from the environment (common.mk): FROST_PURECAP
    # selects the program's build, and FROST_RVY the predecode images of the
    # instruction memory (IMEM_INIT_RVY_FLAG, the generator's --rvy).
    env["FROST_PURECAP"] = "1" if purecap else "0"
    env["FROST_RVY"] = "1" if rvy else "0"
    if hybrid:
        env["FROST_RVY_HYBRID"] = "1"
    else:
        env.pop("FROST_RVY_HYBRID", None)
    # The generator would otherwise take its mode from a simulation's
    # FROST_VERILATOR_EXTRA_ARGS; a bitstream's images follow its own design.
    env.pop("FROST_VERILATOR_EXTRA_ARGS", None)
    if rvy and not imem_generator_has_rvy_mode(project_root):
        print(
            f"Error: {IMEM_INIT_SCRIPT} has no {IMEM_INIT_RVY_OPTION} option, so "
            "it writes RV64C predecode images only; an RVY design cannot boot "
            "on them",
            file=sys.stderr,
        )
        return False
    if purecap:
        llvm_prefix = rvy_llvm_prefix(project_root, env)
        if llvm_prefix is None:
            print(
                f"Error: the purecap build of {app_name} needs the RVY LLVM: set "
                f"{RVY_LLVM_VARIABLE} to its install prefix",
                file=sys.stderr,
            )
            return False
        env[RVY_LLVM_VARIABLE] = llvm_prefix
        # The image is still converted by GNU objcopy (purecap.mk); use the
        # integer toolchain's.
        env.setdefault("FROST_PURECAP_OBJCOPY", f"{env['RISCV_PREFIX']}objcopy")

    try:
        build = "purecap" if purecap else "integer"
        print(f"Compiling {app_name} ({build}) with FPGA_CPU_CLK_FREQ={clock_freq}...")
        make_args = [
            "make",
            "MEM_CONFIG=bram",
            f"FPGA_CPU_CLK_FREQ={clock_freq}",
            *[f"{name}={path}" for name, path in outputs.items()],
        ]
        result = subprocess.run(
            make_args,
            cwd=app_dir,
            env=env,
            capture_output=False,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            return False

        for output_path in outputs.values():
            if not output_path.exists():
                print(
                    f"Error: {output_path.name} not created for {app_name}",
                    file=sys.stderr,
                )
                return False

        return True

    except subprocess.TimeoutExpired:
        print(f"Error: Compilation timed out for {app_name}", file=sys.stderr)
        return False
    except Exception as e:
        print(f"Error compiling {app_name}: {e}", file=sys.stderr)
        return False


@dataclass(frozen=True)
class X3PlaceGate:
    """Post-place gate result at the actual CPU clock and zero added uncertainty."""

    passed: bool
    cpu_period_ns: Decimal
    worst_slack_ns: Decimal


def read_x3_place_gate(path: Path, expected_wns: float | None = None) -> X3PlaceGate:
    """Parse and check the six-field record that x3_post_place_gate.tcl writes.

    Raise OSError if the file is missing, and ValueError if the record is
    malformed, contradicts itself or ``expected_wns``, or used another clock
    period, threshold, or added setup uncertainty. PASS comes from Vivado's
    search for paths with slack below -0.2015 ns, never from the printed worst
    slack. Numbers that differ only within Vivado's three-decimal rounding
    agree; a different printed number is wrong evidence.
    """
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        key, separator, value = line.partition("=")
        if not separator or key in values:
            raise ValueError("malformed or duplicate post-place gate field")
        values[key] = value
    expected_keys = {
        "STATUS",
        "THRESHOLD_NS",
        "CPU_PERIOD_NS",
        "USER_SETUP_UNCERTAINTY_NS",
        "STRICT_BELOW_GATE_PATHS",
        "WORST_SLACK_NS",
    }
    if set(values) != expected_keys:
        raise ValueError("post-place gate must contain exactly six native fields")
    try:
        numbers = {
            key: Decimal(values[key])
            for key in (
                "THRESHOLD_NS",
                "CPU_PERIOD_NS",
                "USER_SETUP_UNCERTAINTY_NS",
                "WORST_SLACK_NS",
            )
        }
        divider = int(os.environ.get("FROST_CPU_CLK_DIV", "1"))
    except (InvalidOperation, ValueError) as error:
        raise ValueError("invalid post-place gate number or CPU divider") from error
    if not all(value.is_finite() for value in numbers.values()):
        raise ValueError("nonfinite post-place gate number")
    if divider not in CPU_CLOCK_DIV_CHOICES:
        raise ValueError("unsupported CPU divider for post-place gate")
    period = numbers["CPU_PERIOD_NS"]
    expected_period = X3_CPU_PERIOD_NS * divider
    # A divided clock's expected period is a multiple of the rounded base
    # period, so it gets a full printed digit (1 ps) of tolerance.
    tolerance = X3_GATE_DISPLAY_TOLERANCE_NS if divider == 1 else Decimal("0.001")
    if abs(period - expected_period) > tolerance:
        raise ValueError(
            "post-place CPU period does not match the selected clock and divider"
        )
    if numbers["THRESHOLD_NS"] != X3_POST_PLACE_GATE_NS or numbers[
        "USER_SETUP_UNCERTAINTY_NS"
    ] != Decimal(str(X3_PLACE_REPORT_UNCERTAINTY_NS)):
        raise ValueError("post-place gate threshold or added uncertainty differs")
    count = values["STRICT_BELOW_GATE_PATHS"]
    if count not in {"0", "1"} or values["STATUS"] != (
        "PASS" if count == "0" else "FAIL"
    ):
        raise ValueError("post-place gate status/count disagree")
    worst = numbers["WORST_SLACK_NS"]
    passed = count == "0"
    # The native search, not this displayed value, decides PASS. It searches
    # half a printed digit below the gate, so a PASS prints the gate or better
    # and a FAIL prints worse; anything else contradicts the search.
    bound = X3_POST_PLACE_GATE_NS - X3_GATE_DISPLAY_TOLERANCE_NS
    if (passed and worst < bound) or (not passed and worst > bound):
        raise ValueError("post-place gate contradicts displayed worst slack")
    if (
        expected_wns is not None
        and abs(worst - Decimal(str(expected_wns))) > X3_GATE_DISPLAY_TOLERANCE_NS
    ):
        raise ValueError("post-place gate and timing report disagree")
    return X3PlaceGate(passed, period, worst)


def x3_place_gate_passes(path: Path, expected_wns: float | None = None) -> bool:
    """Return false for missing/invalid evidence or a native threshold failure."""
    try:
        return read_x3_place_gate(path, expected_wns).passed
    except (OSError, ValueError):
        return False


def file_sha256(path: Path) -> str:
    """Hash checkpoint or gate bytes without loading the checkpoint into memory."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def x3_full_rate() -> bool:
    """Whether this invocation implements the full-rate CPU clock."""
    return int(os.environ.get("FROST_CPU_CLK_DIV", "1")) == 1


def x3_congestion_veto_level() -> int:
    """Return the configured congestion limit, rejecting invalid limits."""
    level = int(
        os.environ.get(
            "FROST_PLACE_CONGESTION_VETO_LEVEL",
            str(X3_PLACE_CONGESTION_VETO_LEVEL_DEFAULT),
        )
    )
    if level < 5:
        raise ValueError("the placer congestion report only measures levels >= 5")
    return level


def x3_quick_route_count() -> int:
    """Resolve and validate the requested probe count before starting Vivado."""
    count = int(
        os.environ.get(
            "FROST_PLACE_QUICK_ROUTE_COUNT",
            str(X3_PLACE_QUICK_ROUTE_COUNT_DEFAULT if x3_full_rate() else 0),
        )
    )
    if count < 0:
        raise ValueError("FROST_PLACE_QUICK_ROUTE_COUNT must be nonnegative")
    return count


def read_x3_route_probe(
    work: Path, prefix: str
) -> tuple[TimingSummary, dict[str, str]]:
    """Require real routed timing, complete routing, and a readable tool log."""
    paths = {
        name: work / f"{prefix}_{name}"
        for name in (
            "timing.rpt",
            "status.rpt",
            "vivado.log",
        )
    }
    log = paths["vivado.log"].read_text()
    if not log.strip():
        raise ValueError("route probe has an empty Vivado log")
    status = paths["status.rpt"].read_text()
    counts = {}
    for name in ("routable nets", "fully routed nets", "nets with routing errors"):
        matches = re.findall(rf"# of {name}\.+\s*:\s*(\d+)\s*:", status)
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous route-status count: {name}")
        counts[name] = int(matches[0])
    if not (
        counts["routable nets"] > 0
        and counts["routable nets"] == counts["fully routed nets"]
        and counts["nets with routing errors"] == 0
    ):
        raise ValueError("route probe left incomplete or conflicting routes")
    timing = extract_timing_from_report(paths["timing.rpt"])
    wns = timing.get("wns_ns")
    if wns is None or not Decimal(str(wns)).is_finite():
        raise ValueError("route probe has no finite WNS")
    return timing, {name: file_sha256(path) for name, path in paths.items()}


def x3_place_binding(
    work_dir: Path, expected_wns: float | None = None, *, probe_input: bool = False
) -> dict[str, object]:
    """Validate placement requirements and hash the evidence for this checkpoint."""
    gate_path = work_dir / "post_place_gate.txt"
    gate = read_x3_place_gate(gate_path, expected_wns)
    binding: dict[str, object] = {
        "schema": "x3_post_place_gate_binding_v1",
        "checkpoint_sha256": file_sha256(work_dir / "post_place.dcp"),
        "gate_sha256": file_sha256(gate_path),
    }
    if x3_full_rate():
        if not gate.passed:
            raise ValueError(
                f"post-place WNS must be {X3_POST_PLACE_GATE_NS} ns or better "
                f"(measured {gate.worst_slack_ns} ns)"
            )
        congestion_path = work_dir / "post_place_congestion.rpt"
        level = extract_max_congestion_level(congestion_path)
        veto = x3_congestion_veto_level()
        if level is None:
            raise ValueError("missing or unrecognized post-place congestion report")
        if level >= veto:
            raise ValueError(
                f"post-place congestion level {level} reaches limit {veto}"
            )
        binding.update(
            schema="x3_post_place_gate_binding_v2",
            congestion_sha256=file_sha256(congestion_path),
            congestion_veto_level=veto,
        )
        if probe_input:
            binding["purpose"] = "route_probe_input"
            return binding
        selection_path = work_dir / "post_place_selection.json"
        selection = json.loads(selection_path.read_text())
        if (
            not isinstance(selection, dict)
            or selection.get("schema") != "x3_place_selection_v1"
        ):
            raise ValueError("missing or invalid placement-selection record")
        probe_count = selection.get("quick_route_count")
        selected = selection.get("selected")
        candidates = selection.get("candidates")
        if (
            type(probe_count) is not int
            or probe_count < 0
            or not isinstance(selected, str)
            or not isinstance(candidates, list)
        ):
            raise ValueError("invalid selected placement or probe count")
        matching = [
            c for c in candidates if isinstance(c, dict) and c.get("label") == selected
        ]
        if len(matching) != 1:
            raise ValueError("placement-selection record has no unique winner")
        winner = matching[0]
        if winner.get("checkpoint_sha256") != binding["checkpoint_sha256"]:
            raise ValueError("selected placement does not match the checkpoint")
        if probe_count:
            timing, hashes = read_x3_route_probe(work_dir, "post_place_quick_route")
            warning = quick_route_log_has_congestion_warning(
                work_dir / "post_place_quick_route_vivado.log"
            )
            if (
                winner.get("quick_route_returncode") != 0
                or winner.get("quick_route_congestion_warning") is not warning
                or winner.get("quick_route_wns_ns") != timing.get("wns_ns")
            ):
                raise ValueError("selected route probe does not match its evidence")
            binding["probe_sha256"] = hashes
        elif x3_quick_route_count() != 0:
            raise ValueError(
                "placement skipped route probes; explicitly retain that override or rerun selection"
            )
        binding.update(
            schema="x3_post_place_gate_binding_v3",
            selection_sha256=file_sha256(selection_path),
            quick_route_count=probe_count,
        )
    return binding


def bind_x3_place_gate(
    work_dir: Path, expected_wns: float | None = None, *, probe_input: bool = False
) -> bool:
    """Bind passing timing and congestion evidence to the placed checkpoint."""
    binding_path = work_dir / "post_place_gate_binding.json"
    binding_path.unlink(missing_ok=True)
    try:
        binding = x3_place_binding(work_dir, expected_wns, probe_input=probe_input)
    except (OSError, ValueError) as error:
        print(f"Error: cannot qualify X3 placement: {error}")
        return False
    binding_path.write_text(json.dumps(binding, indent=2) + "\n")
    return True


def require_x3_post_place_gate(main_work: Path, *, probe_input: bool = False) -> bool:
    """Require unchanged passing placement evidence before downstream work."""
    path = main_work / "post_place_gate.txt"
    try:
        expected_binding = x3_place_binding(main_work, probe_input=probe_input)
        binding_path = main_work / "post_place_gate_binding.json"
        try:
            binding = json.loads(binding_path.read_text())
        except FileNotFoundError as error:
            raise ValueError(
                f"{binding_path.name} is missing, so the placement is "
                "unqualified: rerun the placement step, or restore the "
                "sidecar alongside the checkpoint it was written with"
            ) from error
        if binding != expected_binding:
            raise ValueError(
                "post-place checkpoint, timing, or congestion binding changed"
            )
    except (OSError, ValueError) as error:
        print(f"Error: x3 downstream work requires a valid {path}: {error}")
        return False
    return True


@dataclass(frozen=True)
class X3InputLineage:
    """The consumed parent and qualified placement captured before a launch."""

    parent: dict[str, str]
    placement: dict[str, str]


def stage_outputs(step: str) -> set[str]:
    """Return the checkpoint names a completed stage may produce."""
    outputs = {STEP_PRODUCES_CHECKPOINT[step]}
    if step in FINAL_ELIGIBLE_STEPS:
        outputs.add("final.dcp")
    return outputs


def capture_x3_input_lineage(
    main_work: Path, checkpoint_name: str
) -> X3InputLineage | None:
    """Return the provenance of ``checkpoint_name``, or print why and return None.

    Follow the ``.lineage.json`` sidecars back to post_place.dcp and require
    every recorded hash to match, so an older checkpoint left on disk cannot
    pass as a descendant of a newer qualified placement.
    """
    if not require_x3_post_place_gate(main_work):
        return None
    try:
        gate_path = main_work / "post_place_gate_binding.json"
        gate_binding = json.loads(gate_path.read_text())
        placement = {
            "checkpoint_sha256": gate_binding["checkpoint_sha256"],
            "gate_sha256": gate_binding["gate_sha256"],
            "binding_sha256": file_sha256(gate_path),
        }
        downstream = STEPS[STEPS.index("place") + 1 :]
        allowed_names = {"post_place.dcp", "final.dcp"} | {
            STEP_PRODUCES_CHECKPOINT[step] for step in downstream
        }

        def verify(name: str, visited: set[str]) -> dict[str, str]:
            if name not in allowed_names or name in visited:
                raise ValueError("invalid or cyclic checkpoint lineage")
            digest = file_sha256(main_work / name)
            if name == "post_place.dcp":
                if digest != placement["checkpoint_sha256"]:
                    raise ValueError("placement changed while reading lineage")
                provenance = placement["binding_sha256"]
            else:
                sidecar = (main_work / name).with_suffix(".lineage.json")
                try:
                    raw = sidecar.read_bytes()
                except FileNotFoundError as error:
                    raise ValueError(
                        f"{name} has no {sidecar.name}: its producing stage may "
                        "still be running, or it was copied without its sidecar"
                    ) from error
                record = json.loads(raw)
                if (
                    not isinstance(record, dict)
                    or record.get("stage") not in downstream
                ):
                    raise ValueError("invalid downstream producer stage")
                stage = record["stage"]
                if name not in stage_outputs(stage):
                    raise ValueError("checkpoint does not belong to its producer stage")
                parent = STEP_REQUIRES_CHECKPOINT[stage]
                if parent is None:
                    raise ValueError("downstream checkpoint has no parent")
                expected = {
                    "schema": "x3_checkpoint_lineage_v1",
                    "stage": stage,
                    "checkpoint": name,
                    "checkpoint_sha256": digest,
                    "parent": verify(parent, visited | {name}),
                    "placement": placement,
                }
                if record != expected:
                    raise ValueError("checkpoint, parent, or placement lineage changed")
                provenance = hashlib.sha256(raw).hexdigest()
            return {
                "checkpoint": name,
                "sha256": digest,
                "provenance_sha256": provenance,
            }

        return X3InputLineage(verify(checkpoint_name, set()), placement)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            f"Error: x3 {checkpoint_name} has missing or stale provenance: {error}. "
            "Rerun from post_place_physopt with the current qualified placement; "
            "existing checkpoints and reports are retained. A work directory "
            "moved or copied from elsewhere must bring its *.lineage.json "
            "sidecars and post_place_gate_binding.json with it. If post-place "
            "phys-opt is still running, wait for stage completion or use "
            "--snapshot-physopt-from WORK --build-dir NEW_DIRECTORY to route "
            "a completed sweep independently."
        )
        return None


def begin_x3_downstream_stage(main_work: Path, step: str) -> X3InputLineage | None:
    """Capture the parent and invalidate this stage's completion sidecars."""
    parent = STEP_REQUIRES_CHECKPOINT[step]
    if parent is None:
        return None
    lineage = capture_x3_input_lineage(main_work, parent)
    if lineage is not None:
        # A retry must not inherit an earlier successful completion.
        try:
            for name in stage_outputs(step):
                (main_work / name).with_suffix(".lineage.json").unlink(missing_ok=True)
        except OSError as error:
            print(f"Error: cannot invalidate downstream completion provenance: {error}")
            return None
    return lineage


def bind_x3_output_lineage(
    main_work: Path,
    step: str,
    checkpoint_name: str,
    source_checkpoint: Path,
    consumed: X3InputLineage,
) -> bool:
    """Qualify a promoted output only if its prelaunch input remains unchanged."""
    try:
        if checkpoint_name not in stage_outputs(step):
            raise ValueError("unexpected downstream output name")
        if consumed.parent["checkpoint"] != STEP_REQUIRES_CHECKPOINT[step]:
            raise ValueError("captured parent does not belong to this stage")
        if source_checkpoint.name != f"{_TCL_REPORT_PREFIX[step]}.dcp":
            raise ValueError("unexpected completed worker checkpoint name")
        current = capture_x3_input_lineage(main_work, consumed.parent["checkpoint"])
        if current != consumed:
            raise ValueError("consumed parent or placement changed during the stage")
        digest = file_sha256(source_checkpoint)
        if file_sha256(main_work / checkpoint_name) != digest:
            raise ValueError(
                "promoted checkpoint differs from the completed worker output"
            )
        record = {
            "schema": "x3_checkpoint_lineage_v1",
            "stage": step,
            "checkpoint": checkpoint_name,
            "checkpoint_sha256": digest,
            "parent": consumed.parent,
            "placement": consumed.placement,
        }
        (main_work / checkpoint_name).with_suffix(".lineage.json").write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n"
        )
    except (OSError, ValueError) as error:
        print(f"Error: downstream output remains unqualified: {error}")
        return False
    return True


def snapshot_x3_physopt(
    source_work: Path, build_dir: Path, *, gty_rx_eq: str | None = None
) -> bool:
    """Copy a completed post-place phys-opt result into a new build directory.

    Accept a finished stage with a valid sidecar, or a completed sweep with a
    valid launch manifest and iteration record. Validate netlist schema and
    GTY RX equalization before creating ``build_dir`` or copying checkpoints.
    Leave the source unchanged and write a new sidecar for downstream validation.
    """
    source_work = source_work.resolve()
    build_dir = build_dir.resolve()
    created = False
    try:
        if build_dir.exists() or build_dir.is_relative_to(source_work):
            raise ValueError("the snapshot build directory must be new and separate")
        source_config_path = source_work / X3_NETLIST_CONFIG_NAME
        source_config = read_x3_netlist_config(source_work)
        resolved_gty_rx_eq: str | None = None
        if board_has_gty("x3"):
            expected_gty = (
                gty_rx_eq if gty_rx_eq is not None else selected_gty_rx_eq(os.environ)
            )
            resolved_gty_rx_eq = require_gty_rx_eq(source_config, expected_gty)
        verify_stage(source_work, "x3", "post_place.dcp")
        consumed = capture_x3_input_lineage(source_work, "post_place.dcp")
        if consumed is None:
            raise ValueError("the source placement is not qualified")
        sidecar = source_work / "post_place_physopt.lineage.json"
        watched_records: dict[Path, bytes] = {
            source_config_path: source_config_path.read_bytes()
        }
        metadata: dict[str, object] = {
            "schema": "x3_physopt_snapshot_v1",
            "source_work": str(source_work),
        }
        if resolved_gty_rx_eq is not None:
            metadata["gty_rx_eq"] = resolved_gty_rx_eq
        if sidecar.exists():
            qualified = capture_x3_input_lineage(source_work, "post_place_physopt.dcp")
            if qualified is None:
                raise ValueError("the completed source stage has stale lineage")
            source_dir, prefix = source_work, "post_place_physopt"
            expected_digest = qualified.parent["sha256"]
            watched_records[sidecar] = sidecar.read_bytes()
            metadata["source_kind"] = "completed_stage"
        else:
            source_dir = source_work.parent / "work_post_place_physopt_Sweep"
            prefix = "phys_opt"
            launch_path = source_dir / "phys_opt_launch.json"
            iteration_path = source_dir / "phys_opt_iteration.json"
            if not launch_path.exists():
                raise ValueError(
                    "phys_opt_launch.json is missing: post-place phys-opt has "
                    "not started, or it was launched without that file and can "
                    "be snapshotted only after it finishes; no restart is needed"
                )
            if not iteration_path.exists():
                raise ValueError(
                    "phys-opt has not published a completed sweep yet; retry "
                    "after the first sweep finishes"
                )
            for path in (launch_path, iteration_path):
                watched_records[path] = path.read_bytes()
            launch = json.loads(watched_records[launch_path])
            iteration = json.loads(watched_records[iteration_path])
            if not isinstance(launch, dict) or not isinstance(iteration, dict):
                raise ValueError("phys-opt launch and iteration must be JSON objects")
            run_id = launch.get("run_id")
            if (
                not isinstance(run_id, str)
                or re.fullmatch(r"[0-9a-f]{32}", run_id) is None
                or launch
                != {
                    "schema": "x3_physopt_launch_v1",
                    "run_id": run_id,
                    "parent": consumed.parent,
                    "placement": consumed.placement,
                }
                or iteration.get("schema") != "x3_physopt_iteration_v1"
                or iteration.get("run_id") != run_id
                or type(iteration.get("sweep")) is not int
                or iteration["sweep"] < 1
            ):
                raise ValueError(
                    "the completed sweep does not match its qualified launch"
                )
            expected_digest = iteration["checkpoint_sha256"]
            metadata.update(
                source_kind="completed_sweep", run_id=run_id, sweep=iteration["sweep"]
            )

        source_checkpoint = source_dir / f"{prefix}.dcp"
        if file_sha256(source_checkpoint) != expected_digest:
            raise ValueError(
                "the source sweep is being replaced; retry after publication"
            )
        sources = {
            name: source_work / name
            for name in (
                "post_synth.dcp",
                "post_synth.stage.json",
                "post_opt.dcp",
                "post_opt.stage.json",
                "post_place.dcp",
                "post_place.stage.json",
                "post_place_gate.txt",
                "post_place_gate_binding.json",
            )
        }
        for name in (
            "post_place_congestion.rpt",
            "post_place_selection.json",
            "post_place_quick_route_timing.rpt",
            "post_place_quick_route_congestion.rpt",
            "post_place_quick_route_vivado.log",
            "post_place_quick_route_status.rpt",
        ):
            if (source_work / name).is_file():
                sources[name] = source_work / name
        sources[source_config_path.name] = source_config_path
        for suffix in (
            "_timing.rpt",
            "_util.rpt",
            "_high_fanout.rpt",
            "_failing_paths.csv",
        ):
            report = source_dir / f"{prefix}{suffix}"
            if report.exists():
                sources[f"post_place_physopt{suffix}"] = report
        digests = {name: file_sha256(path) for name, path in sources.items()}

        # Copy rather than link: the running stage may rewrite the source, and a
        # symlink or hard link could then see the new content.
        build_dir.mkdir(parents=True, exist_ok=False)
        created = True
        work = build_dir / "work"
        work.mkdir()
        temporary_checkpoint = build_dir / "phys_opt.dcp"
        shutil.copy2(source_checkpoint, temporary_checkpoint)
        if file_sha256(temporary_checkpoint) != expected_digest:
            raise ValueError("the checkpoint changed while copying; retry the snapshot")
        with zipfile.ZipFile(temporary_checkpoint) as checkpoint_archive:
            if checkpoint_archive.testzip() is not None:
                raise ValueError("the completed checkpoint archive is corrupt")
        for name, path in sources.items():
            shutil.copy2(path, work / name)
            if (
                file_sha256(work / name) != digests[name]
                or file_sha256(path) != digests[name]
            ):
                raise ValueError(f"{name} changed while copying; retry the snapshot")
        if (
            file_sha256(source_checkpoint) != expected_digest
            or any(path.read_bytes() != raw for path, raw in watched_records.items())
            or capture_x3_input_lineage(source_work, "post_place.dcp") != consumed
            or capture_x3_input_lineage(work, "post_place.dcp") != consumed
        ):
            raise ValueError(
                "the source generation changed while copying; retry the snapshot"
            )
        verify_stage(work, "x3", "post_place.dcp")
        shutil.copy2(temporary_checkpoint, work / "post_place_physopt.dcp")
        if not bind_x3_output_lineage(
            work,
            "post_place_physopt",
            "post_place_physopt.dcp",
            temporary_checkpoint,
            consumed,
        ):
            raise ValueError("could not qualify the frozen checkpoint")
        temporary_checkpoint.unlink()
        metadata["checkpoint_sha256"] = expected_digest
        metadata["netlist_config_sha256"] = digests[X3_NETLIST_CONFIG_NAME]
        (work / "physopt_snapshot.json").write_text(
            json.dumps(metadata, indent=2) + "\n"
        )
        print(f"Frozen phys-opt snapshot: {work / 'post_place_physopt.dcp'}")
        print(f"Snapshot SHA256: {expected_digest}")
        return True
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        zipfile.BadZipFile,
    ) as error:
        if created:
            shutil.rmtree(build_dir)
        print(f"Error: cannot snapshot phys-opt: {error}")
        return False


def require_rtl_reads_fp_switches(selected: Mapping[str, int]) -> None:
    """Reject a non-default switch that the RTL packages of this checkout do not read.

    Synthesis would ignore the define, and the netlist record would then name
    hardware that the checkpoint does not have.
    """
    overrides = {
        name: value
        for name, value in selected.items()
        if value != (MUL_LANES_DEFAULT if name == MUL_LANES_ENV else FP_SWITCHES[name])
    }
    if not overrides:
        return

    cpu = BOARD_DESIGN_DIR.parents[1] / "hw/rtl/cpu_and_mem/cpu"
    for package in ("riscv_pkg.sv", "vector/vec_pkg.sv"):
        # Preserve line boundaries so a directive after a comment stays visible.
        source = re.sub(
            r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"',
            lambda match: " " + "\n" * match[0].count("\n"),
            (cpu / package).read_text(),
            flags=re.S,
        )
        for name in re.findall(r"(?m)^[ \t]*`ifdef[ \t]+(\w+)\b", source):
            overrides.pop(name, None)
        if not overrides:
            return

    name, value = next(iter(overrides.items()))
    raise ValueError(f"{name}={value} has no effect: this RTL does not read it")


def require_x3_netlist_configuration(
    main_work: Path,
    cpu_clock_div: int,
    ddr_capacity_log2_bytes: int,
    normal_fetch_lines: int = 256,
    perf_counters: int | None = None,
    vector: bool = True,
    vector_fp_lanes: int = 4,
    fp_switches: Mapping[str, int] | None = None,
    gty_rx_eq: str | None = None,
    rvy: bool = False,
    rvy_hybrid: bool = False,
) -> dict[str, Any] | None:
    """Return the synthesis settings if they match all requested resume options."""
    if fp_switches is None:
        fp_switches = selected_fp_switches({}, vector=vector, vlen=256)
    try:
        config = read_x3_netlist_config(main_work)
        if (
            config["cpu_base_clock_hz"] != BOARD_CONFIG["x3"]["clock_freq"]
            or config["cpu_clock_div"] != cpu_clock_div
            or config["ddr_capacity_log2_bytes"] != ddr_capacity_log2_bytes
            or config["normal_fetch_lines"] != normal_fetch_lines
            or config["rvy"] != int(rvy)
            or config["rvy_hybrid"] != int(rvy_hybrid)
        ):
            raise ValueError("checkpoint configuration differs from the X3 build")
        if perf_counters is not None and config["perf_counters"] != perf_counters:
            raise ValueError("--perf-counters setting conflicts with the X3 checkpoint")
        if config["vector"] != vector:
            raise ValueError(
                "the checkpoint includes the vector unit; omit --no-vector"
                if config["vector"]
                else "the checkpoint omits the vector unit; pass --no-vector"
            )
        if vector and config["vector_fp_lanes"] != vector_fp_lanes:
            raise ValueError("--vector-fp-lanes conflicts with the X3 checkpoint")
        require_fp_switches(config, fp_switches)
        if board_has_gty("x3"):
            expected_gty = (
                gty_rx_eq if gty_rx_eq is not None else selected_gty_rx_eq(os.environ)
            )
            require_gty_rx_eq(config, expected_gty)
    except (OSError, ValueError) as error:
        print(
            f"Error: cannot resume X3 netlist configuration: {error}. "
            "Use the checkpoint's configuration or restart synthesis."
        )
        return None
    return config


STAGE_REPORTS = ("_timing.rpt", "_util.rpt", "_high_fanout.rpt", "_failing_paths.csv")


def design_digest(board: str) -> str:
    """Identify the Tcl and constraint inputs that travel with a checkpoint."""
    constraints = BOARD_DESIGN_DIR.parents[1] / "boards" / board / "constr"
    digest = hashlib.sha256()
    for path in sorted(
        (
            *BOARD_DESIGN_DIR.glob("*.tcl"),
            *constraints.glob("*.tcl"),
            *constraints.glob("*.xdc"),
        )
    ):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def stage_record(work: Path, board: str, step: str, checkpoint: str) -> dict[str, str]:
    """Bind a completed stage to its board, synthesis options and exact parent."""
    if step not in STEPS or checkpoint not in stage_outputs(step):
        raise ValueError(f"Wrong producing stage for {checkpoint}")
    config = X3_NETLIST_CONFIG_NAME if board == "x3" else VCU118_NETLIST_CONFIG_NAME
    parent = STEP_REQUIRES_CHECKPOINT[step]
    return {
        "board": board,
        "step": step,
        "checkpoint": checkpoint,
        "sha256": file_sha256(work / checkpoint),
        "config": file_sha256(work / config),
        "design": design_digest(board),
        "parent": verify_stage(work, board, parent) if parent else "",
    }


def verify_stage(work: Path, board: str, checkpoint: str) -> str:
    """Verify the chain back to synthesis. X3 has separate lineage after placement."""
    path = (work / checkpoint).with_suffix(".stage.json")
    raw = path.read_bytes()
    record = json.loads(raw)
    if not isinstance(record, dict) or record != stage_record(
        work, board, record.get("step", ""), checkpoint
    ):
        raise ValueError(f"Stale or mismatched {board} stage record for {checkpoint}")
    return hashlib.sha256(raw).hexdigest()


def stage_input(work: Path, board: str, step: str) -> str | None:
    """Capture the parent before work and invalidate completion before a retry."""
    try:
        parent = STEP_REQUIRES_CHECKPOINT[step]
        identity = verify_stage(work, board, parent) if parent else ""
        for output in stage_outputs(step):
            (work / output).with_suffix(".stage.json").unlink(missing_ok=True)
        return identity
    except (OSError, ValueError) as error:
        print(f"Error: cannot resume {board} {step}: {error}. Restart synthesis.")
        return None


def finish_stage(
    work: Path, board: str, step: str, checkpoint: str, worker: Path, parent: str
) -> bool:
    """Record completion only after rechecking the input and promoted bytes."""
    try:
        record = stage_record(work, board, step, checkpoint)
        if record["parent"] != parent or record["sha256"] != file_sha256(
            worker / f"{_TCL_REPORT_PREFIX[step]}.dcp"
        ):
            raise ValueError("Input or output changed during the stage")
        (work / checkpoint).with_suffix(".stage.json").write_text(
            json.dumps(record, indent=2) + "\n"
        )
        return True
    except (OSError, ValueError) as error:
        print(f"Error: cannot qualify {checkpoint}: {error}")
        return False


def stage_files_present(worker: Path, prefix: str) -> bool:
    """Only accept the exact set of stage products from this worker."""
    for suffix in (".dcp", *STAGE_REPORTS):
        path = worker / f"{prefix}{suffix}"
        if not path.is_file() or not path.stat().st_size:
            print(f"Error: missing or empty stage output {path}")
            return False
    return True


def copy_results_to_main_work(
    work_dir: Path,
    main_work: Path,
    checkpoint_name: str,
    report_prefix: str,
    source_report_prefix: str | None = None,
    *,
    board: str = "x3",
    step: str | None = None,
) -> bool:
    """Promote a step's checkpoint and reports into the main work directory.

    Clear the producing stage's old checkpoint and reports and those of
    later stages before publishing, including when the new output is final.dcp.
    Synthesis and optimization also clear ad hoc optimization audits. A new
    post-synth checkpoint records the synthesis-time netlist options
    (``netlist_config.json``) needed by downstream stages.
    """
    try:
        prefix = source_report_prefix or report_prefix
        if not stage_files_present(work_dir, prefix):
            return False

        # Start at the producing stage even when its output is promoted as final.
        start = (
            STEPS.index(step)
            if step is not None
            else [STEP_REPORT_PREFIX[stage] for stage in STEPS].index(report_prefix)
        )
        _publish_stage_files(
            work_dir, main_work, checkpoint_name, report_prefix, prefix, board, start
        )
        return True
    except OSError as error:
        print(f"Error: cannot publish {checkpoint_name} from {work_dir}: {error}")
        return False


def _publish_stage_files(
    work_dir: Path,
    main_work: Path,
    checkpoint_name: str,
    report_prefix: str,
    prefix: str,
    board: str,
    start: int,
) -> None:
    """Replace the producing stage and invalidate its downstream products."""
    (main_work / "completed_reports.json").unlink(missing_ok=True)
    for stage in STEPS[start:]:
        checkpoint = main_work / STEP_PRODUCES_CHECKPOINT[stage]
        checkpoint.with_suffix(".stage.json").unlink(missing_ok=True)
        checkpoint.with_suffix(".lineage.json").unlink(missing_ok=True)
        checkpoint.unlink(missing_ok=True)
        stage_prefix = STEP_REPORT_PREFIX[stage]
        for suffix in (*STAGE_REPORTS, "_congestion.rpt", "_vivado.log"):
            (main_work / f"{stage_prefix}{suffix}").unlink(missing_ok=True)
    if report_prefix == "post_synth":
        for name in (X3_NETLIST_CONFIG_NAME, VCU118_NETLIST_CONFIG_NAME):
            (main_work / name).unlink(missing_ok=True)

    dst = main_work / checkpoint_name
    shutil.copy2(work_dir / f"{prefix}.dcp", dst)
    print(f"  Checkpoint: {dst}")
    if report_prefix == "post_synth" and board == "x3":
        # Save the synthesis-time PERF_COUNTERS and transceiver settings; later
        # artifacts do not record the options needed to select compatible software
        # or resume safely.
        vector = os.environ.get("FROST_VECTOR", "1") != "0"
        perf_counters = int(os.environ.get("FROST_PERF_COUNTERS", "0") == "1")
        fp_switches = selected_fp_switches(os.environ, vector=vector, vlen=256)
        # An RVY netlist records rvy=1; the design without RVY writes no key,
        # so its configuration file is unchanged.
        rvy_config = {"rvy": 1} if os.environ.get("FROST_RVY") == "1" else {}
        # A Zyhybrid netlist also records rvy_hybrid=1.
        if os.environ.get("FROST_RVY_HYBRID") == "1":
            rvy_config["rvy_hybrid"] = 1
        payload: dict[str, Any] = {
            **rvy_config,
            "schema": X3_NETLIST_SCHEMA,
            "perf_counters": perf_counters,
            "vector": vector,
            "vector_fp_lanes": int(os.environ.get("FROST_VECTOR_FP_LANES", "4"))
            if vector
            else 0,
            "fp_switches": fp_switches,
            "debug_ila": os.environ.get("FROST_DEBUG_ILA") == "1",
            "normal_fetch_lines": int(
                os.environ.get("FROST_NORMAL_FETCH_LINES", "256")
            ),
            "cpu_base_clock_hz": BOARD_CONFIG["x3"]["clock_freq"],
            "cpu_clock_div": int(os.environ.get("FROST_CPU_CLK_DIV", "1")),
            "ddr_capacity_log2_bytes": int(os.environ["FROST_DDR_CAPACITY_LOG2_BYTES"]),
        }
        if board_has_gty(board):
            payload["gty_rx_eq"] = selected_gty_rx_eq(os.environ)
        (main_work / X3_NETLIST_CONFIG_NAME).write_text(
            json.dumps(payload, indent=2) + "\n"
        )
        gty_note = (
            f" GTY_RX_EQ={payload['gty_rx_eq']}" if "gty_rx_eq" in payload else ""
        )
        print(
            f"  Netlist options: PERF_COUNTERS={perf_counters} VECTOR={int(vector)}"
            f"{gty_note} ({main_work / X3_NETLIST_CONFIG_NAME})"
        )

    if report_prefix in {"post_synth", "post_opt"}:
        (main_work / "post_place_gate.txt").unlink(missing_ok=True)
        (main_work / "post_place_gate_binding.json").unlink(missing_ok=True)
        (main_work / "post_place_selection.json").unlink(missing_ok=True)
        for stale_pattern in (
            "audit_post_opt_*",
            "post_opt_fence_*",
            "post_place_gate_*.rpt",
            "post_place_quick_route_*",
        ):
            for stale_audit in main_work.glob(stale_pattern):
                if stale_audit.is_file() or stale_audit.is_symlink():
                    stale_audit.unlink()

    if report_prefix in {
        "post_synth",
        "post_opt",
        "post_place",
    }:
        # A later synthesis/optimization or an explicitly selected placement
        # supersedes the default recipe's reference and verification records.
        for pattern in (
            "post_place_reference*",
            "post_place_recipe.json",
            "post_place_incremental_reuse.rpt",
            "post_place_verification_timing.rpt",
            "post_place_route_status.rpt",
            "post_place_mux_reference.tcldict",
            "post_place_guidance.tcldict",
            "post_place_drc.rpt",
        ):
            for stale in main_work.glob(pattern):
                if stale.is_file() or stale.is_symlink():
                    stale.unlink()
    if report_prefix == "post_place":
        # This decision belongs to this exact promoted placement; never use
        # a glob fallback that could pick up another stage's stale evidence.
        destination = main_work / "post_place_gate.txt"
        destination.unlink(missing_ok=True)
        (main_work / "post_place_gate_binding.json").unlink(missing_ok=True)
        source_gate = work_dir / "post_place_gate.txt"
        if source_gate.is_file():
            shutil.copy2(source_gate, destination)
        # Drop obsolete audit files from reused build directories.
        for retired_audit in (
            "post_place_flush_guidance_audit.tcldict",
            "post_place_pin_swap_audit.txt",
            "post_place_group_audit.txt",
            "post_place_pc_compressed_tail_timing.rpt",
        ):
            (main_work / retired_audit).unlink(missing_ok=True)
        for suffix in ("worst", "cpu", "below"):
            report_name = f"post_place_gate_{suffix}.rpt"
            destination_report = main_work / report_name
            destination_report.unlink(missing_ok=True)
            source_report = work_dir / report_name
            if source_report.is_file():
                shutil.copy2(source_report, destination_report)

    for suffix in (*STAGE_REPORTS, "_congestion.rpt"):
        source = work_dir / f"{prefix}{suffix}"
        if source.is_file():
            shutil.copy2(source, main_work / f"{report_prefix}{suffix}")

    vivado_log = work_dir / "vivado.log"
    if vivado_log.exists():
        dst = main_work / f"{report_prefix}_vivado.log"
        shutil.copy2(vivado_log, dst)


def format_sweep_ns(value: float | None) -> str:
    """Format a timing value for compact sweep result tables."""
    return "N/A" if value is None else f"{value:.3f}"


def format_sweep_elapsed(seconds: float | None) -> str:
    """Format elapsed seconds for compact sweep result tables."""
    if seconds is None:
        return "N/A"
    seconds_i = int(round(seconds))
    minutes, sec = divmod(seconds_i, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:d}h{minutes:02d}m"
    if minutes:
        return f"{minutes:d}m{sec:02d}s"
    return f"{sec:d}s"


def directive_sweep_rank_wns(run: DirectiveSweepRun) -> float | None:
    """Return the WNS used to rank a directive sweep run.

    Both placement and router reports use actual zero added setup uncertainty.
    """
    return run.wns


def placement_seed_wns(run: DirectiveSweepRun) -> float | None:
    """Estimate seed WNS; the limiting clock/path may differ under that seed."""
    rank_wns = directive_sweep_rank_wns(run)
    if rank_wns is None or run.setup_uncertainty_ns is None:
        return None
    return rank_wns - run.setup_uncertainty_ns


def directive_sweep_rank_key(run: DirectiveSweepRun) -> tuple[int, float, float]:
    """Sort runs best-first by comparison WNS, then reported TNS.

    Runs without WNS data (failed/launch-error) sort last; among equal-WNS
    runs, a missing TNS ranks worst, matching the best-run selection logic.
    """
    rank_wns = directive_sweep_rank_wns(run)
    if rank_wns is None:
        return (1, 0.0, 0.0)
    return (
        0,
        -rank_wns,
        -(run.tns if run.tns is not None else float("-inf")),
    )


def run_x3_place_quick_route_probes(
    script_dir: Path,
    candidates: list[DirectiveSweepRun],
    vivado_path: str,
    max_jobs: int = DEFAULT_MAX_JOBS,
) -> None:
    """Quick-route candidates at real constraints and record their timing.

    Every probe uses the same, cheapest router directive. Probe results fill
    ``quick_route_*``; promotion still uses the untouched ``post_place.dcp``.
    At most ``max_jobs`` probes run concurrently.
    """
    if max_jobs < 1:
        raise ValueError("max_jobs must be positive")
    active: list[tuple[DirectiveSweepRun, subprocess.Popen[bytes], TextIO, float]] = []
    next_candidate = 0
    previous = _install_vivado_handlers()
    try:
        while next_candidate < len(candidates) or active:
            while next_candidate < len(candidates) and len(active) < max_jobs:
                run = candidates[next_candidate]
                next_candidate += 1
                run.watch = VivadoExitWatch()
                run.quick_route_wns = None
                run.quick_route_tns = None
                run.quick_route_warning = False
                run.quick_route_error = None
                checkpoint = run.work_dir / "post_place.dcp"
                if not checkpoint.exists():
                    run.quick_route_returncode = -1
                    print(f"  quick-route skip {run.label}: missing {checkpoint}")
                    continue
                if not require_x3_post_place_gate(run.work_dir, probe_input=True):
                    run.quick_route_returncode = -1
                    print(
                        f"  quick-route skip {run.label}: post-place gate not qualified"
                    )
                    continue
                stdout_path = run.work_dir / "quick_route_stdout.log"
                command = [
                    vivado_path,
                    "-mode",
                    "batch",
                    "-source",
                    str(script_dir / "build_step.tcl"),
                    "-nojournal",
                    "-log",
                    "quick_route_vivado.log",
                    "-tclargs",
                    "x3",
                    "quick_route",
                    "RuntimeOptimized",
                    str(checkpoint),
                    "0",
                ]
                stdout_handle = None
                try:
                    for name in (
                        "quick_route_timing.rpt",
                        "quick_route_status.rpt",
                        "quick_route_vivado.log",
                        "quick_route_congestion.rpt",
                    ):
                        (run.work_dir / name).unlink(missing_ok=True)
                    stdout_handle = stdout_path.open("w")
                    process = subprocess.Popen(
                        command,
                        cwd=run.work_dir,
                        stdout=stdout_handle,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except OSError as e:
                    if stdout_handle is not None:
                        stdout_handle.close()
                    run.quick_route_returncode = -1
                    print(f"  quick-route launch failed for {run.label}: {e}")
                    continue
                active.append((run, process, stdout_handle, time.monotonic()))
                print(f"  quick-route {run.label:<30} pid={process.pid}")

            for entry in list(active):
                run, process, stdout_handle, started = entry
                returncode = process.poll()
                if returncode is None:
                    returncode = run.watch.check(
                        process, run.work_dir / "quick_route_vivado.log"
                    )
                if returncode is None:
                    continue
                stdout_handle.close()
                run.quick_route_returncode = returncode
                run.quick_route_elapsed_s = time.monotonic() - started
                if returncode == 0:
                    try:
                        if not require_x3_post_place_gate(
                            run.work_dir, probe_input=True
                        ):
                            raise ValueError(
                                "placement evidence changed during its route probe"
                            )
                        timing, _hashes = read_x3_route_probe(
                            run.work_dir, "quick_route"
                        )
                        run.quick_route_wns = timing.get("wns_ns")
                        run.quick_route_tns = timing.get("tns_ns")
                    except (OSError, ValueError) as error:
                        run.quick_route_returncode = -1
                        run.quick_route_error = str(error)
                        print(f"  quick-route rejected {run.label}: {error}")
                run.quick_route_warning = quick_route_log_has_congestion_warning(
                    run.work_dir / "quick_route_vivado.log"
                )
                warn_text = (
                    " [router congestion warning]" if run.quick_route_warning else ""
                )
                print(
                    f"  Finished quick-route {run.label:<30} routed "
                    f"WNS={format_sweep_ns(run.quick_route_wns)} ns{warn_text} "
                    f"({format_sweep_elapsed(run.quick_route_elapsed_s)})"
                )
                active.remove(entry)
            if active and (
                next_candidate == len(candidates) or len(active) == max_jobs
            ):
                time.sleep(5)
    except BaseException as error:
        # Use separate runtime records so cleanup cannot overwrite the
        # placement processes' return codes or elapsed times.
        probe_runs = [
            DirectiveSweepRun(
                directive=run.directive,
                label=run.label,
                work_dir=run.work_dir,
                stdout_path=run.work_dir / "quick_route_stdout.log",
                process=process,
                stdout_handle=stdout_handle,
                start_time=started,
            )
            for run, process, stdout_handle, started in active
        ]
        terminate_x3_directive_sweep_runs(probe_runs, "quick-route probes")
        if isinstance(error, KeyboardInterrupt):
            raise SystemExit(130) from error
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def x3_place_quick_route_rank_key(run: DirectiveSweepRun) -> tuple[int, float, float]:
    """Rank probes by absence of a congestion warning, then routed WNS and TNS."""
    assert run.quick_route_wns is not None
    return (
        1 if run.quick_route_warning else 0,
        -run.quick_route_wns,
        -(run.quick_route_tns if run.quick_route_tns is not None else float("-inf")),
    )


def select_x3_place_best_run(
    script_dir: Path,
    runs: list[DirectiveSweepRun],
    vivado_path: str,
    max_jobs: int = DEFAULT_MAX_JOBS,
) -> DirectiveSweepRun | None:
    """Select a placement satisfying timing, congestion, and requested probes.

    Full-rate candidates cannot fall back past either placement requirement.
    A requested probe must complete routing without errors, including when
    only one placement survives. A congestion warning lowers its rank but
    cannot predict timing closure after the full flow's phys-opt and routing.
    """
    eligible = [
        run
        for run in runs
        if run.returncode == 0
        and run.wns is not None
        and (run.work_dir / "post_place.dcp").is_file()
    ]
    if not eligible:
        return None

    full_rate = x3_full_rate()
    for run in eligible:
        run.congestion_level = extract_max_congestion_level(
            run.work_dir / "post_place_congestion.rpt"
        )
        # The native gate passes when every path's slack prints as -0.201 ns
        # or better.
        run.timing_gate_passed = x3_place_gate_passes(
            run.work_dir / "post_place_gate.txt", run.wns
        )
    passing = [run for run in eligible if run.timing_gate_passed]
    if not passing:
        print(
            f"\nError: no placement meets the {X3_POST_PLACE_GATE_NS} ns timing requirement."
        )
        return None
    eligible = passing

    veto_level = x3_congestion_veto_level()
    survivors = [
        run
        for run in eligible
        if not full_rate
        or (run.congestion_level is not None and run.congestion_level < veto_level)
    ]
    for run in eligible:
        run.congestion_vetoed = run not in survivors
    if not survivors:
        print(
            f"\nError: no timing-passing placement has valid congestion evidence "
            f"below level {veto_level}. No candidate is qualified."
        )
        return None
    elif len(survivors) < len(eligible):
        print(
            f"\nCongestion veto (level >= {veto_level}) removed "
            f"{len(eligible) - len(survivors)}/{len(eligible)} place seeds"
        )

    survivors_ranked = sorted(survivors, key=directive_sweep_rank_key)
    quick_route_count = x3_quick_route_count()
    if quick_route_count == 0:
        return survivors_ranked[0]

    candidates = [
        run
        for run in survivors_ranked[:quick_route_count]
        if bind_x3_place_gate(run.work_dir, run.wns, probe_input=True)
    ]
    print(
        f"\nQuick-route probing the top {len(candidates)} surviving seeds "
        f"(congestion warning, routed WNS, then TNS decide):"
    )
    run_x3_place_quick_route_probes(
        script_dir, candidates, vivado_path, max_jobs=max_jobs
    )

    probed = [
        run
        for run in candidates
        if run.quick_route_returncode == 0 and run.quick_route_wns is not None
    ]
    if not probed:
        print(
            "Error: no requested quick-route probe completed routing without "
            "errors and with usable timing. No candidate is qualified."
        )
        return None
    winner = min(probed, key=x3_place_quick_route_rank_key)
    if winner.quick_route_warning:
        print(
            f"Warning: selected {winner.label} has a route-probe congestion "
            "warning. Full implementation is still required to assess timing closure."
        )
    return winner


def print_x3_directive_sweep_matrix(
    runs: list[DirectiveSweepRun],
    best_run: DirectiveSweepRun | None,
    title: str,
) -> None:
    """Print a compact matrix of x3 directive sweep results, best WNS first."""
    show_placement_wns = any(run.setup_uncertainty_ns is not None for run in runs)
    label_width = max(30, max((len(run.label) for run in runs), default=0))

    print(f"\n{title}:")
    if show_placement_wns:
        print(
            f"{'Sel':<3} {'Directive':<{label_width}} {'Status':<10} "
            f"{'WNS@0':>9} {'Seed est.':>11} {'TNS@0':>11} "
            f"{'Cong':>5} {'RouteWNS':>9} "
            f"{'Failing EP':>14} {'Elapsed':>8}"
        )
        print("-" * (91 + label_width))
    else:
        print(
            f"{'Sel':<3} {'Directive':<{label_width}} {'Status':<10} "
            f"{'WNS(ns)':>9} {'TNS(ns)':>11} {'Failing EP':>14} {'Elapsed':>8}"
        )
        print("-" * (63 + label_width))

    for run in sorted(runs, key=directive_sweep_rank_key):
        if run.launch_error:
            status = "LAUNCH"
        elif run.returncode is None:
            status = "UNKNOWN"
        elif run.returncode != 0:
            status = f"FAIL {run.returncode}"
        elif run.wns is None:
            status = "NO WNS"
        elif run.timing_gate_passed is False:
            status = "TIMEVETO"
        elif run.congestion_vetoed:
            status = "CONGVETO"
        else:
            status = "OK"

        failing = "N/A"
        if run.failing_endpoints is not None and run.total_endpoints is not None:
            failing = f"{run.failing_endpoints}/{run.total_endpoints}"

        selected = "*" if best_run is run else ""
        if show_placement_wns:
            congestion = (
                "N/A"
                if run.congestion_level is None
                else "none"
                if run.congestion_level == 0
                else str(run.congestion_level)
            )
            route_wns = format_sweep_ns(run.quick_route_wns)
            if run.quick_route_warning:
                route_wns += "!"
            print(
                f"{selected:<3} {run.label:<{label_width}} {status:<10} "
                f"{format_sweep_ns(directive_sweep_rank_wns(run)):>9} "
                f"{format_sweep_ns(placement_seed_wns(run)):>11} "
                f"{format_sweep_ns(run.tns):>11} "
                f"{congestion:>5} {route_wns:>9} "
                f"{failing:>14} "
                f"{format_sweep_elapsed(run.elapsed_s):>8}"
            )
        else:
            print(
                f"{selected:<3} {run.label:<{label_width}} {status:<10} "
                f"{format_sweep_ns(run.wns):>9} "
                f"{format_sweep_ns(run.tns):>11} "
                f"{failing:>14} "
                f"{format_sweep_elapsed(run.elapsed_s):>8}"
            )

    if show_placement_wns:
        print(
            "    (Cong = worst reported placer congestion window level; "
            "none = no windows reported at the reporting threshold "
            "(default 5), not zero congestion; TIMEVETO = failed timing requirement; "
            "CONGVETO = disqualified by "
            "reported level; RouteWNS = quick-route probe at real "
            "constraints, '!' = router congestion warning)"
        )


def close_directive_sweep_logs(runs: list[DirectiveSweepRun]) -> None:
    """Close any log handles left open by active sweep processes."""
    for run in runs:
        if run.stdout_handle is not None:
            run.stdout_handle.close()
            run.stdout_handle = None


def terminate_x3_directive_sweep_runs(
    runs: list[DirectiveSweepRun],
    description: str,
) -> None:
    """Terminate active x3 Vivado process groups for a directive sweep."""
    active_runs = [
        run for run in runs if run.process is not None and run.process.poll() is None
    ]
    if not active_runs:
        close_directive_sweep_logs(runs)
        return

    print(f"\nTerminating active x3 {description} Vivado runs...")
    for run in active_runs:
        process = run.process
        if process is None:
            continue
        print(f"  SIGTERM {run.label:<30} pid={process.pid}")
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as e:
            print(f"  Warning: failed to terminate {run.label}: {e}")

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if all(
            run.process is None or run.process.poll() is not None for run in active_runs
        ):
            break
        time.sleep(0.5)

    still_running = [
        run
        for run in active_runs
        if run.process is not None and run.process.poll() is None
    ]
    if still_running:
        print(f"Forcing remaining x3 {description} Vivado runs down...")
        for run in still_running:
            process = run.process
            if process is None:
                continue
            print(f"  SIGKILL {run.label:<30} pid={process.pid}")
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as e:
                print(f"  Warning: failed to kill {run.label}: {e}")

    for run in runs:
        process = run.process
        if process is None:
            continue
        try:
            run.returncode = process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            run.returncode = process.poll()
        if run.start_time is not None and run.elapsed_s is None:
            run.elapsed_s = time.monotonic() - run.start_time

    close_directive_sweep_logs(runs)


def read_log_tail(path: Path, offset: int) -> tuple[str, int]:
    """Return the text appended to ``path`` since ``offset`` and the new offset.

    A missing file yields no text; a truncated one (offset past the end) is read
    again from the beginning. Partial UTF-8 at the end of a write is replaced
    rather than raised, since Vivado logs mix encodings.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return "", offset
    if size < offset:
        offset = 0
    if size == offset:
        return "", offset
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(size - offset)
    return data.decode("utf-8", errors="replace"), offset + len(data)


def run_x3_step_directive_sweep(
    script_dir: Path,
    step: str,
    directives: list[str],
    sweep_kind: str,
    vivado_path: str,
    keep_temps: bool = False,
    setup_uncertainties_ns: list[float] | None = None,
    include_extra_seeds: bool = True,
    max_jobs: int = DEFAULT_MAX_JOBS,
    build_dir: Path | None = None,
    additional_place_runs: list[DirectiveSweepRun] | None = None,
) -> tuple[bool, float | None, str]:
    """Run X3 candidates with bounded concurrency and promote the best.

    Rank routes by closure, then WNS and TNS. Placement uses select_x3_place_best_run for
    congestion checks and quick-route ranking. Export each requested uncertainty
    as FROST_PLACE_SETUP_UNCERTAINTY; eligible LOW integer-RS bloat variants join
    their controls unless a bloat environment variable overrides them.
    Each candidate places once, without post-place netlist edits. max_jobs caps
    both placement and probe concurrency without changing selection.
    """
    if max_jobs < 1:
        raise ValueError("max_jobs must be positive")
    if additional_place_runs and step != "place":
        raise ValueError("additional placements can only join the place sweep")
    if step == "place":
        x3_congestion_veto_level()
        x3_quick_route_count()
    board_name = "x3"
    tcl_report_prefix = _TCL_REPORT_PREFIX[step]
    board_build = build_dir if build_dir is not None else script_dir / board_name
    main_work = board_build / "work"
    # Validate the input checkpoint and GTY mode before mutating files or launching Vivado.
    try:
        require_board_gty_rx_eq(main_work, board_name)
    except (OSError, ValueError) as error:
        print(
            f"Error: cannot resume {board_name} {step}: {error}. "
            "Use the checkpoint's configuration or restart synthesis."
        )
        return False, None, ""
    main_work.mkdir(parents=True, exist_ok=True)
    if step in STEPS[STEPS.index("place") + 1 :] and not require_x3_post_place_gate(
        main_work
    ):
        return False, None, ""
    if step == "place":
        (main_work / "post_place_gate.txt").unlink(missing_ok=True)
        (main_work / "post_place_gate_binding.json").unlink(missing_ok=True)
        (main_work / "post_place_selection.json").unlink(missing_ok=True)
    required_checkpoint = STEP_REQUIRES_CHECKPOINT[step]
    if required_checkpoint is None:
        print(f"Error: x3 {step} sweep requires an input checkpoint")
        return False, None, ""
    input_checkpoint = main_work / required_checkpoint
    if not input_checkpoint.exists():
        print(f"Error: Required checkpoint not found: {input_checkpoint}")
        return False, None, ""
    place_parent = stage_input(main_work, board_name, step) if step == "place" else ""
    if place_parent is None:
        return False, None, ""
    place_input_hash = file_sha256(input_checkpoint) if step == "place" else None
    for run in additional_place_runs or []:
        try:
            recipe = json.loads((run.work_dir / "post_place_recipe.json").read_text())
            if (
                not isinstance(recipe, dict)
                or recipe.get("post_opt_sha256") != place_input_hash
            ):
                raise ValueError(
                    "guided candidate consumed a different post-opt checkpoint"
                )
        except (OSError, ValueError) as error:
            print(f"Error: cannot admit {run.label}: {error}")
            return False, None, ""

    consumed_lineage = None
    if step in STEPS[STEPS.index("place") + 1 :]:
        consumed_lineage = begin_x3_downstream_stage(main_work, step)
        if consumed_lineage is None:
            return False, None, ""

    route_note = ""
    if step == "route":
        route_note = " (with -tns_cleanup)"
    elif step == "second_route":
        route_note = " (without -tns_cleanup)"

    print(f"\n{'=' * 70}")
    print(f"STEP: {step.upper()} - X3 {sweep_kind} directive sweep{route_note}")
    print(f"{'=' * 70}\n")

    if setup_uncertainties_ns:
        sweep_jobs = make_x3_place_sweep_candidates(
            directives,
            setup_uncertainties_ns,
            os.environ,
            include_extra_seeds=include_extra_seeds,
        )
        extra_jobs = [
            candidate
            for candidate in sweep_jobs
            if candidate.cell_bloat_factor is None
            and not (
                candidate.directive in directives
                and candidate.setup_uncertainty_ns in setup_uncertainties_ns
            )
        ]
        bloat_jobs = [
            candidate
            for candidate in sweep_jobs
            if candidate.cell_bloat_factor is not None
        ]
        uncertainty_list = ", ".join(f"{u:.3f}" for u in setup_uncertainties_ns)
        extra_list = ", ".join(candidate.label for candidate in extra_jobs)
        extra_note = f" + vetted extra seeds ({extra_list})" if extra_jobs else ""
        bloat_list = ", ".join(candidate.label for candidate in bloat_jobs)
        bloat_note = f" + LOW integer-RS variants ({bloat_list})" if bloat_jobs else ""
        print(
            f"Scheduling {len(sweep_jobs)} jobs: {len(directives)} "
            f"{sweep_kind} directives x {len(setup_uncertainties_ns)} "
            f"overconstraint seeds ({uncertainty_list} ns setup uncertainty)"
            f"{extra_note}{bloat_note}:"
        )
    else:
        sweep_jobs = [DirectiveSweepCandidate(directive) for directive in directives]
        print(f"Scheduling {len(sweep_jobs)} {sweep_kind} directive jobs:")

    print(f"  Up to {max_jobs} Vivado jobs at a time (--jobs); remaining jobs queue.")

    # A sweep of one job has nothing to compare, so its Vivado output streams
    # to the terminal instead of sitting silently in the work directory.
    stream_single_job = len(sweep_jobs) + len(additional_place_runs or []) == 1
    stream_offset = 0

    runs: list[DirectiveSweepRun] = list(additional_place_runs or [])
    next_candidate = 0
    pending: set[int] = set()
    previous = _install_vivado_handlers()
    try:
        while next_candidate < len(sweep_jobs) or pending:
            while next_candidate < len(sweep_jobs) and len(pending) < max_jobs:
                candidate = sweep_jobs[next_candidate]
                next_candidate += 1
                directive = candidate.directive
                uncertainty_ns = candidate.setup_uncertainty_ns
                label = candidate.label
                job_env = (
                    candidate.environment(os.environ)
                    if step == "place" or uncertainty_ns is not None
                    else None
                )

                work_dir = board_build / f"work_{step}_{label}"
                if work_dir.exists():
                    shutil.rmtree(work_dir)
                work_dir.mkdir(parents=True, exist_ok=True)

                stdout_path = work_dir / "build_step_stdout.log"
                vivado_command = [
                    vivado_path,
                    "-mode",
                    "batch",
                    "-source",
                    str(script_dir / "build_step.tcl"),
                    "-nojournal",
                    "-tclargs",
                    board_name,
                    step,
                    directive,
                    str(input_checkpoint),
                    "0",
                ]

                run = DirectiveSweepRun(
                    directive=directive,
                    label=label,
                    work_dir=work_dir,
                    stdout_path=stdout_path,
                    setup_uncertainty_ns=uncertainty_ns,
                    cell_bloat_factor=candidate.cell_bloat_factor,
                    cell_bloat_cells=candidate.cell_bloat_cells,
                )
                runs.append(run)

                stdout_handle = None
                try:
                    stdout_handle = stdout_path.open("w")
                    process = subprocess.Popen(
                        vivado_command,
                        cwd=work_dir,
                        stdout=stdout_handle,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env=job_env,
                    )
                    run.process = process
                    run.stdout_handle = stdout_handle
                    run.start_time = time.monotonic()
                    print(
                        f"  {label:<30} pid={process.pid:<8} "
                        f"log={work_dir / 'vivado.log'}"
                    )
                except OSError as e:
                    if stdout_handle is not None:
                        stdout_handle.close()
                    run.returncode = -1
                    run.elapsed_s = 0.0
                    run.launch_error = str(e)
                    print(f"  {label:<30} launch failed: {e}")

                if run.process is not None:
                    pending.add(len(runs) - 1)
                    if stream_single_job:
                        print(f"\n--- streaming {run.label} ({run.stdout_path}) ---")
            if stream_single_job:
                text, stream_offset = read_log_tail(runs[0].stdout_path, stream_offset)
                if text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
            for idx in list(pending):
                run = runs[idx]
                running_process = run.process
                if running_process is None:
                    pending.remove(idx)
                    continue
                returncode = running_process.poll()
                if returncode is None:
                    returncode = run.watch.check(
                        running_process, run.work_dir / "vivado.log"
                    )
                if returncode is None:
                    continue

                run.returncode = returncode
                if run.start_time is not None:
                    run.elapsed_s = time.monotonic() - run.start_time
                if run.stdout_handle is not None:
                    run.stdout_handle.close()
                    run.stdout_handle = None
                if stream_single_job:
                    text, stream_offset = read_log_tail(run.stdout_path, stream_offset)
                    if text:
                        sys.stdout.write(text)
                    sys.stdout.write(f"--- end of {run.label} output ---\n")
                    sys.stdout.flush()

                timing_rpt = run.work_dir / f"{tcl_report_prefix}_timing.rpt"
                if returncode == 0 and run.cell_bloat_factor is not None:
                    if run.cell_bloat_cells is None or not (
                        x3_place_cell_bloat_override_is_valid(
                            run.stdout_path, run.cell_bloat_factor, run.cell_bloat_cells
                        )
                    ):
                        returncode = -1
                        run.returncode = returncode
                        run.launch_error = (
                            "missing or invalid single-cell integer-RS bloat match"
                        )

                if returncode == 0:
                    timing = extract_timing_from_report(timing_rpt)
                    if "pulse_total" not in timing:
                        run.returncode = -1
                        run.launch_error = (
                            "missing or incomplete whole-design timing summary"
                        )
                        timing = {}
                    run.closed = timing_met(timing)
                    run.wns = timing.get("wns_ns")
                    run.tns = timing.get("tns_ns")
                    run.failing_endpoints = timing.get("failing_endpoints")
                    run.total_endpoints = timing.get("total_endpoints")

                    if run.wns is None:
                        result = "completed without timing data"
                    elif run.setup_uncertainty_ns is not None:
                        result = (
                            f"WNS@0={format_sweep_ns(directive_sweep_rank_wns(run))} "
                            f"ns, estimated WNS@seed="
                            f"{format_sweep_ns(placement_seed_wns(run))} ns, "
                            f"TNS@0={format_sweep_ns(run.tns)} ns"
                        )
                    else:
                        result = (
                            f"WNS={format_sweep_ns(run.wns)} ns, "
                            f"TNS={format_sweep_ns(run.tns)} ns"
                        )
                else:
                    result = f"failed with exit code {returncode}"

                print(
                    f"  Finished {run.label:<30} {result} "
                    f"({format_sweep_elapsed(run.elapsed_s)})"
                )
                pending.remove(idx)

            if pending and (
                next_candidate == len(sweep_jobs) or len(pending) == max_jobs
            ):
                time.sleep(1 if stream_single_job else 5)
    except BaseException as error:
        terminate_x3_directive_sweep_runs(runs, f"{sweep_kind} sweep")
        if isinstance(error, KeyboardInterrupt):
            raise SystemExit(130) from error
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    if step == "place":
        if (
            not input_checkpoint.is_file()
            or file_sha256(input_checkpoint) != place_input_hash
        ):
            print(
                "Error: post-opt checkpoint changed during placement; rerun the sweep."
            )
            return False, None, ""
        best_run = select_x3_place_best_run(
            script_dir, runs, vivado_path, max_jobs=max_jobs
        )
        (main_work / "post_place_selection.json").write_text(
            json.dumps(
                {
                    "schema": "x3_place_selection_v1",
                    "selected": best_run.label if best_run is not None else None,
                    "congestion_veto_level": x3_congestion_veto_level(),
                    "quick_route_count": x3_quick_route_count(),
                    "post_opt_sha256": place_input_hash,
                    "candidates": [
                        {
                            "label": run.label,
                            "returncode": run.returncode,
                            "placed_wns_ns": run.wns,
                            "placed_tns_ns": run.tns,
                            "timing_gate_passed": run.timing_gate_passed,
                            "congestion_level": run.congestion_level,
                            "congestion_vetoed": run.congestion_vetoed,
                            "quick_route_returncode": run.quick_route_returncode,
                            "quick_route_wns_ns": run.quick_route_wns,
                            "quick_route_tns_ns": run.quick_route_tns,
                            "quick_route_congestion_warning": run.quick_route_warning,
                            "quick_route_error": run.quick_route_error,
                            "checkpoint_sha256": file_sha256(
                                run.work_dir / "post_place.dcp"
                            )
                            if (run.work_dir / "post_place.dcp").is_file()
                            else None,
                        }
                        for run in runs
                    ],
                },
                indent=2,
            )
            + "\n"
        )
    else:
        eligible_runs = [
            run
            for run in runs
            if run.returncode == 0
            and run.wns is not None
            and stage_files_present(run.work_dir, tcl_report_prefix)
        ]
        best_run = min(
            eligible_runs,
            key=lambda run: (
                not run.closed,
                not setup_timing_met(run.wns, run.tns, run.failing_endpoints),
                directive_sweep_rank_key(run),
            ),
            default=None,
        )

    print_x3_directive_sweep_matrix(
        runs,
        best_run,
        f"X3 {step} {sweep_kind} directive sweep results",
    )

    if best_run is None:
        print(
            f"\nError: No x3 {sweep_kind} candidate satisfies the selection requirements"
        )
        print(f"Leaving {sweep_kind} work directories in place for debugging.")
        return False, None, ""

    if step in FINAL_ELIGIBLE_STEPS and best_run.closed:
        checkpoint_name = "final.dcp"
        report_prefix = "final"
    else:
        checkpoint_name = STEP_PRODUCES_CHECKPOINT[step]
        report_prefix = STEP_REPORT_PREFIX[step]

    if best_run.setup_uncertainty_ns is not None:
        quick_route_note = ""
        if best_run.quick_route_wns is not None:
            quick_route_note = (
                f", quick-routed WNS={format_sweep_ns(best_run.quick_route_wns)} ns"
            )
        congestion_note = ""
        if best_run.congestion_level == 0:
            congestion_note = ", no congestion windows reported"
        elif best_run.congestion_level is not None:
            congestion_note = (
                f", worst reported congestion level {best_run.congestion_level}"
            )
        print(
            f"\nSelected x3 {sweep_kind} directive for {step}: {best_run.label} "
            f"(WNS@0={format_sweep_ns(directive_sweep_rank_wns(best_run))} ns, "
            f"estimated WNS@seed={format_sweep_ns(placement_seed_wns(best_run))} ns, "
            f"TNS@0={format_sweep_ns(best_run.tns)} ns"
            f"{congestion_note}{quick_route_note})"
        )
    else:
        print(
            f"\nSelected x3 {sweep_kind} directive for {step}: {best_run.label} "
            f"(WNS={format_sweep_ns(best_run.wns)} ns, "
            f"TNS={format_sweep_ns(best_run.tns)} ns)"
        )
    print(f"  Output: {checkpoint_name} + {report_prefix}_*.rpt")

    if not copy_results_to_main_work(
        best_run.work_dir,
        main_work,
        checkpoint_name,
        report_prefix,
        source_report_prefix=tcl_report_prefix,
        step=step,
    ):
        return False, None, ""

    # Preserve the winning probe before deleting per-seed directories.
    if step == "place":
        # Keep the selected guidance's provenance, but never attach another
        # candidate's reference or pin constraints to a conventional winner.
        for name in X3_GUIDED_PLACE_EVIDENCE:
            source = best_run.work_dir / name
            if source.is_file():
                shutil.copy2(source, main_work / name)
        for quick_route_name in (
            "quick_route_timing.rpt",
            "quick_route_congestion.rpt",
            "quick_route_vivado.log",
            "quick_route_status.rpt",
        ):
            quick_route_src = best_run.work_dir / quick_route_name
            quick_route_dst = main_work / f"post_place_{quick_route_name}"
            quick_route_dst.unlink(missing_ok=True)
            if quick_route_src.exists():
                shutil.copy2(quick_route_src, quick_route_dst)

    promoted_checkpoint = main_work / checkpoint_name
    promoted_timing = main_work / f"{report_prefix}_timing.rpt"
    if not promoted_checkpoint.exists() or not promoted_timing.exists():
        print(
            f"Error: Selected {sweep_kind} run did not produce the expected "
            f"{checkpoint_name}/{report_prefix}_timing.rpt outputs"
        )
        return False, None, ""

    if step == "place" and not bind_x3_place_gate(main_work, best_run.wns):
        print(
            "Error: could not bind post-place timing evidence; checkpoint and reports preserved. No downstream work started."
        )
        return False, best_run.wns, report_prefix

    if consumed_lineage is not None and not bind_x3_output_lineage(
        main_work,
        step,
        checkpoint_name,
        best_run.work_dir / f"{tcl_report_prefix}.dcp",
        consumed_lineage,
    ):
        return False, best_run.wns, report_prefix

    if step == "place" and not finish_stage(
        main_work, board_name, step, checkpoint_name, best_run.work_dir, place_parent
    ):
        return False, None, ""

    record_reports(main_work, board_name, report_prefix)
    failed_runs = [run for run in runs if run.returncode not in (0, None)]
    failed_run_ids = {id(run) for run in failed_runs}
    if keep_temps:
        print(f"Keeping x3 {sweep_kind} sweep work directories.")
    else:
        for run in runs:
            if id(run) in failed_run_ids:
                continue
            shutil.rmtree(run.work_dir)
        if failed_runs:
            print(f"\nFailed {sweep_kind} work directories were left for debugging:")
            for run in failed_runs:
                print(f"  {run.label}: {run.work_dir}")

    return True, best_run.wns, report_prefix


# Step execution


X3_GUIDED_PLACE_EVIDENCE = (
    "post_place_recipe.json",
    "post_place_reference.dcp",
    "post_place_reference_timing.rpt",
    "post_place_reference_congestion.rpt",
    "post_place_reference_gate.txt",
    "post_place_reference_vivado.log",
    "post_place_guidance.tcldict",
    "post_place_verification_timing.rpt",
    "post_place_verify_vivado.log",
    "post_place_route_status.rpt",
    "post_place_drc.rpt",
)


def run_x3_default_place(
    script_dir: Path,
    vivado_path: str,
    build_dir: Path | None = None,
    max_jobs: int = DEFAULT_MAX_JOBS,
    keep_temps: bool = False,
) -> tuple[bool, float | None, str]:
    """Generate local guidance and submit it to the normal placer selection."""
    x3_congestion_veto_level()
    x3_quick_route_count()
    board_build = build_dir if build_dir is not None else script_dir / "x3"
    work = board_build / "work"
    try:
        require_board_gty_rx_eq(work, "x3")
    except (OSError, ValueError) as error:
        print(
            f"Error: cannot resume x3 place: {error}. "
            "Use the checkpoint's configuration or restart synthesis."
        )
        return False, None, ""
    started = time.monotonic()
    success, wns, prefix = run_x3_guided_place_candidate(
        script_dir, vivado_path, build_dir=build_dir
    )
    if not success:
        return False, wns, prefix

    candidate_work = board_build / "work_place_LocalGuidance"
    if candidate_work.exists():
        shutil.rmtree(candidate_work)
    candidate_work.mkdir(parents=True)
    standard_files = (
        "post_place.dcp",
        "post_place_timing.rpt",
        "post_place_util.rpt",
        "post_place_high_fanout.rpt",
        "post_place_failing_paths.csv",
        "post_place_congestion.rpt",
        "post_place_gate.txt",
        "post_place_gate_cpu.rpt",
        "post_place_gate_worst.rpt",
        "post_place_gate_below.rpt",
    )
    for name in (*standard_files, *X3_GUIDED_PLACE_EVIDENCE):
        source = work / name
        if source.is_file():
            source.replace(candidate_work / name)
    (work / "post_place_vivado.log").replace(candidate_work / "vivado.log")
    timing = extract_timing_from_report(candidate_work / "post_place_timing.rpt")
    candidate = DirectiveSweepRun(
        directive="Quick",
        label="LocalGuidance",
        work_dir=candidate_work,
        stdout_path=candidate_work / "vivado.log",
        returncode=0,
        elapsed_s=time.monotonic() - started,
        setup_uncertainty_ns=0.325,
        wns=wns,
        tns=timing.get("tns_ns"),
        cell_bloat_factor="MEDIUM",
        cell_bloat_cells=X3_GUIDED_PLACE_BLOAT_CELLS,
    )
    return run_x3_step_directive_sweep(
        script_dir,
        "place",
        X3_PLACER_SWEEP_DIRECTIVES,
        "placer",
        vivado_path,
        keep_temps=keep_temps,
        setup_uncertainties_ns=make_x3_place_setup_uncertainties_ns(
            X3_PLACE_DEFAULT_SETUP_UNCERTAINTY_COUNT
        ),
        max_jobs=max_jobs,
        build_dir=build_dir,
        additional_place_runs=[candidate],
    )


def require_x3_default_place_input(work: Path) -> bool:
    """Check the optimized checkpoint and its timing report for default placement."""
    opt_wns = extract_timing_from_report(work / "post_opt_timing.rpt").get("wns_ns")
    if (work / "post_opt.dcp").is_file() and opt_wns is not None and opt_wns >= 0:
        return True
    print(
        "Error: default X3 placement requires the current post-opt checkpoint with WNS >= 0 ns."
    )
    return False


def run_x3_guided_place_candidate(
    script_dir: Path,
    vivado_path: str,
    build_dir: Path | None = None,
    *,
    cell_bloat_cells: str | None = None,
    cell_bloat_matches: tuple[int | None, ...] | None = None,
) -> tuple[bool, float | None, str]:
    """Measure a guided candidate from the current post-opt netlist in work/.

    Generate a reference, derive local constraints, place, and verify in a
    separate read-only Vivado process. The caller must still submit the result
    to congestion checks and route probes.
    ``cell_bloat_cells`` is a space-separated list of cell name patterns;
    every pattern must match exactly one cell in each placement pass unless
    ``cell_bloat_matches`` explicitly allows a nonempty group for that pattern.
    """
    if cell_bloat_cells is None:
        cell_bloat_cells = X3_GUIDED_PLACE_BLOAT_CELLS
        if cell_bloat_matches is None:
            cell_bloat_matches = X3_GUIDED_PLACE_BLOAT_MATCHES
    board_build = build_dir if build_dir is not None else script_dir / "x3"
    work = board_build / "work"
    try:
        require_board_gty_rx_eq(work, "x3")
    except (OSError, ValueError) as error:
        print(
            f"Error: cannot resume x3 place: {error}. "
            "Use the checkpoint's configuration or restart synthesis."
        )
        return False, None, ""
    work.mkdir(parents=True, exist_ok=True)
    gate_path = work / "post_place_gate.txt"
    for name in (
        "post_place_gate.txt",
        "post_place_gate_binding.json",
        "post_place_recipe.json",
    ):
        (work / name).unlink(missing_ok=True)
    post_opt = work / "post_opt.dcp"
    if not require_x3_default_place_input(work):
        return False, None, ""

    # Explicit sweep controls are handled by the caller. The default recipe's
    # settings are fixed for both passes, independent of inherited seed values.
    environment = dict(os.environ)
    environment["FROST_PLACE_SETUP_UNCERTAINTY"] = "0.325"
    environment["FROST_PLACE_CELL_BLOAT"] = "MEDIUM"
    environment["FROST_PLACE_CELL_BLOAT_CELLS"] = cell_bloat_cells
    suffixes = (
        ".dcp",
        "_timing.rpt",
        "_util.rpt",
        "_high_fanout.rpt",
        "_failing_paths.csv",
        "_congestion.rpt",
        "_gate.txt",
        "_gate_worst.rpt",
        "_gate_cpu.rpt",
        "_gate_below.rpt",
        "_group_audit.txt",
        "_pc_compressed_tail_timing.rpt",
    )
    for prefix in ("post_place", "post_place_reference"):
        for suffix in suffixes:
            (work / f"{prefix}{suffix}").unlink(missing_ok=True)
    for suffix in (
        "_incremental_reuse.rpt",
        "_verification_timing.rpt",
        "_route_status.rpt",
        "_mux_reference.tcldict",
        "_guidance.tcldict",
        "_drc.rpt",
    ):
        (work / f"post_place{suffix}").unlink(missing_ok=True)

    def launch(step: str, checkpoint: Path, mode: str, log_name: str) -> bool:
        command = [
            vivado_path,
            "-mode",
            "batch",
            "-source",
            str(script_dir / "build_step.tcl"),
            "-nojournal",
            "-log",
            log_name,
            "-tclargs",
            "x3",
            step,
            "Quick" if mode == "guided" else "ExtraNetDelay_high",
            str(checkpoint),
            "0",
        ]
        if mode:
            command.extend(["", mode])
        print(f"\nX3 placement: {mode or step}; work directory: {work}", flush=True)
        if run_vivado_step(command, work, environment) != 0:
            return False
        if step == "place" and not x3_place_cell_bloat_override_is_valid(
            work / log_name, "MEDIUM", cell_bloat_cells, cell_bloat_matches
        ):
            raise ValueError(f"{mode} placement did not apply the requested cell bloat")
        return True

    try:
        post_opt_hash = file_sha256(post_opt)
        if not launch(
            "place", post_opt, "reference", "post_place_reference_vivado.log"
        ):
            return False, None, ""
        reference_wns = extract_timing_from_report(work / "post_place_timing.rpt").get(
            "wns_ns"
        )
        if reference_wns is None or not (work / "post_place.dcp").is_file():
            raise ValueError(
                "reference placement did not produce a checkpoint and timing report"
            )
        read_x3_place_gate(gate_path, reference_wns)
        if file_sha256(post_opt) != post_opt_hash:
            raise ValueError("post-opt checkpoint changed during reference placement")
        for suffix in suffixes:
            source = work / f"post_place{suffix}"
            if source.exists():
                source.replace(work / f"post_place_reference{suffix}")
        reference = work / "post_place_reference.dcp"
        reference_hash = file_sha256(reference)
        if not launch("place", reference, "guided", "post_place_vivado.log"):
            return False, None, ""
        wns = extract_timing_from_report(work / "post_place_timing.rpt").get("wns_ns")
        if wns is None:
            raise ValueError("guided placement did not produce a timing report")
        placed_gate = read_x3_place_gate(gate_path, wns)
        placed_hash = file_sha256(work / "post_place.dcp")
        gate_path.unlink()
        if not launch(
            "verify_place", work / "post_place.dcp", "", "post_place_verify_vivado.log"
        ):
            return False, wns, "post_place"
        if (
            read_x3_place_gate(gate_path, wns) != placed_gate
            or file_sha256(work / "post_place.dcp") != placed_hash
        ):
            raise ValueError(
                "clean-reopen verification changed the checkpoint or its timing"
            )
        if file_sha256(post_opt) != post_opt_hash:
            raise ValueError("post-opt checkpoint changed during guided placement")
        if file_sha256(reference) != reference_hash:
            raise ValueError("reference checkpoint changed during guided placement")
        (work / "post_place_recipe.json").write_text(
            json.dumps(
                {
                    "schema": "x3_place_recipe_v2",
                    "post_opt_sha256": post_opt_hash,
                    "reference_sha256": reference_hash,
                    "guidance_sha256": file_sha256(
                        work / "post_place_guidance.tcldict"
                    ),
                    "checkpoint_sha256": placed_hash,
                    "reference_wns_ns": reference_wns,
                    "post_place_wns_ns": wns,
                    "clock_root": "X1Y9",
                    "placement_uncertainty_ns": 0.325,
                    "cell_bloat": "MEDIUM",
                    "cell_bloat_cells": cell_bloat_cells,
                    "cell_bloat_matches": cell_bloat_matches
                    if cell_bloat_matches is not None
                    else [1] * len(cell_bloat_cells.split()),
                    "final_directive": "Quick",
                    "guidance": "current-reference local floorplan",
                    "scoring_uncertainty_ns": 0.0,
                    "clean_reopen_verified": True,
                },
                indent=2,
            )
            + "\n"
        )
    except (OSError, ValueError) as error:
        print(f"Error: {error}. Placement reports remain in {work}.")
        (work / "post_place_gate_binding.json").unlink(missing_ok=True)
        return False, None, "post_place"
    print(
        f"\nMeasured guided placement WNS: {wns:.3f} ns "
        f"(reference {reference_wns:.3f} ns); congestion/probe selection still required"
    )
    return True, wns, "post_place"


def run_step(
    script_dir: Path,
    board_name: str,
    step: str,
    directive: str,
    vivado_path: str,
    software_mem_dir: Path | None = None,
    retiming: bool = False,
    keep_temps: bool = False,
    build_dir: Path | None = None,
) -> tuple[bool, float | None, str]:
    """Run a single build step with the given directive.

    Returns (success, wns_ns, actual_report_prefix). actual_report_prefix is
    "final" when the step's outputs were promoted to final.dcp/final_*.rpt
    (final-eligible step with all timing checks met, or post_second_route_physopt
    unconditionally),
    otherwise the step's own prefix from STEP_REPORT_PREFIX.
    """
    board_build = build_dir if build_dir is not None else script_dir / board_name
    main_work = board_build / "work"
    if step != "synth":
        try:
            require_board_gty_rx_eq(main_work, board_name)
        except (OSError, ValueError) as error:
            print(
                f"Error: cannot resume {board_name} {step}: {error}. "
                "Use the checkpoint's configuration or restart synthesis."
            )
            return False, None, ""

    main_work.mkdir(parents=True, exist_ok=True)
    if (
        board_name == "x3"
        and step in STEPS[STEPS.index("place") + 1 :]
        and not require_x3_post_place_gate(main_work)
    ):
        return False, None, ""
    required_checkpoint = STEP_REQUIRES_CHECKPOINT[step]
    if required_checkpoint:
        input_checkpoint = main_work / required_checkpoint
        if not input_checkpoint.exists():
            print(f"Error: Required checkpoint not found: {input_checkpoint}")
            return False, None, ""
    else:
        input_checkpoint = None

    consumed_lineage = None
    if board_name == "x3" and step in STEPS[STEPS.index("place") + 1 :]:
        consumed_lineage = begin_x3_downstream_stage(main_work, step)
        if consumed_lineage is None:
            return False, None, ""

    tcl_report_prefix = _TCL_REPORT_PREFIX[step]
    parent_identity = ""
    if consumed_lineage is None:
        identity = stage_input(main_work, board_name, step)
        if identity is None:
            return False, None, ""
        parent_identity = identity
    work_dir = board_build / f"work_{step}_{directive}"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)
    if board_name == "x3" and step == "place":
        for directory in (main_work, work_dir):
            (directory / "post_place_gate.txt").unlink(missing_ok=True)
            (directory / "post_place_gate_binding.json").unlink(missing_ok=True)

    print(f"\n{'=' * 70}")
    print(f"STEP: {step.upper()} — Directive: {directive}")
    print(f"{'=' * 70}\n")

    vivado_command = [
        vivado_path,
        "-mode",
        "batch",
        "-source",
        str(script_dir / "build_step.tcl"),
        "-nojournal",
        "-tclargs",
        board_name,
        step,
        directive,
        str(input_checkpoint) if input_checkpoint else "",
        "1" if retiming else "0",
    ]
    if software_mem_dir is not None:
        vivado_command.append(str(software_mem_dir))

    if step == "post_place_physopt" and consumed_lineage is not None:
        # --snapshot-physopt-from uses this input record to copy completed
        # sweeps while the worker continues optimizing its checkpoint.
        (work_dir / "phys_opt_launch.json").write_text(
            json.dumps(
                {
                    "schema": "x3_physopt_launch_v1",
                    "run_id": uuid.uuid4().hex,
                    "parent": consumed_lineage.parent,
                    "placement": consumed_lineage.placement,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        (work_dir / "phys_opt_iteration.json").unlink(missing_ok=True)
    returncode = run_vivado_step(vivado_command, work_dir)

    if returncode != 0:
        print(f"\n  [FAIL] {step} / {directive} (exit code {returncode})")
        return False, None, ""

    timing_rpt = work_dir / f"{tcl_report_prefix}_timing.rpt"
    timing = extract_timing_from_report(timing_rpt)
    wns = timing.get("wns_ns")
    if (
        wns is None
        or "pulse_total" not in timing
        or not stage_files_present(work_dir, tcl_report_prefix)
    ):
        print(f"Error: incomplete {step} output or missing timing data")
        return False, None, ""
    closed = timing_met(timing)

    # Closing stages promote final.*; the last stage already uses that prefix.
    if step in FINAL_ELIGIBLE_STEPS and closed:
        checkpoint_name = "final.dcp"
        report_prefix = "final"
    else:
        checkpoint_name = STEP_PRODUCES_CHECKPOINT[step]
        report_prefix = STEP_REPORT_PREFIX[step]

    tns = timing["tns_ns"]
    failing = timing["failing_endpoints"]
    total = timing["total_endpoints"]
    met = "TIMING MET" if closed else f"WNS: {wns:.3f} ns"
    print(f"\n  [DONE] {step} / {directive} ({met})")
    print(
        f"  WNS: {wns:.3f} ns | TNS: {tns:.3f} ns | Failing endpoints: {failing}/{total}"
    )
    print(f"  Output: {checkpoint_name} + {report_prefix}_*.rpt")

    if not copy_results_to_main_work(
        work_dir,
        main_work,
        checkpoint_name,
        report_prefix,
        source_report_prefix=tcl_report_prefix,
        step=step,
        board=board_name,
    ):
        return False, None, ""

    if (
        board_name == "x3"
        and step == "place"
        and not bind_x3_place_gate(main_work, wns)
    ):
        print(
            "Error: could not bind post-place timing evidence; checkpoint and reports preserved."
        )
        return False, wns, report_prefix

    if consumed_lineage is not None and not bind_x3_output_lineage(
        main_work,
        step,
        checkpoint_name,
        work_dir / f"{tcl_report_prefix}.dcp",
        consumed_lineage,
    ):
        return False, wns, report_prefix

    if step == "synth" and board_name == "vcu118":
        vector = os.environ["FROST_VECTOR"] == "1"
        vcu118_gty = (
            selected_gty_rx_eq(os.environ)
            if board_has_gty(board_name)
            else GTY_RX_EQ_DEFAULT
        )
        write_vcu118_netlist_config(
            main_work,
            vector=vector,
            vlen=int(os.environ["FROST_VLEN"]),
            vector_fp_lanes=int(os.environ.get("FROST_VECTOR_FP_LANES", "2")),
            cpu_clock_hz=int(
                os.environ.get(VCU118_CPU_CLOCK_ENV)
                or (
                    VCU118_VECTOR_CLOCK_FREQ
                    if vector
                    else BOARD_CONFIG[board_name]["clock_freq"]
                )
            ),
            misaligned_hw=os.environ["FROST_MISALIGNED_HW"] == "1",
            rvy=os.environ.get("FROST_RVY") == "1",
            rvy_hybrid=os.environ.get("FROST_RVY_HYBRID") == "1",
            perf_counters=int(os.environ.get("FROST_PERF_COUNTERS", "0")),
            ddr_capacity_log2_bytes=int(os.environ["FROST_DDR_CAPACITY_LOG2_BYTES"]),
            memory_link_stages=int(os.environ.get("FROST_MEMORY_LINK_STAGES", "0")),
            split_cluster_slr1=os.environ.get("FROST_SPLIT_CLUSTER_SLR1") == "1",
            fp_switches=selected_fp_switches(
                os.environ, vector=vector, vlen=int(os.environ["FROST_VLEN"])
            ),
            gty_rx_eq=vcu118_gty,
        )
    if consumed_lineage is None and not finish_stage(
        main_work, board_name, step, checkpoint_name, work_dir, parent_identity
    ):
        return False, None, ""

    record_reports(main_work, board_name, report_prefix)
    if not keep_temps:
        shutil.rmtree(work_dir)

    return True, wns, report_prefix


def explain_silent_vivado_exit(
    log_path: Path, returncode: int, stale_log: str | None = None
) -> None:
    """Say so when a failed Vivado step left no ERROR line and no ``Exiting Vivado``.

    That log ends mid-run: the process was killed from outside (another session
    stopping Vivado, the OOM killer) or crashed, and the plain "exit code 1" would
    otherwise look like an unexplained tool failure.
    """
    try:
        text = log_path.read_text(errors="replace")
    except OSError:
        print(
            f"  Vivado exited with code {returncode} and its log {log_path} cannot be read"
        )
        return
    if stale_log is not None and text == stale_log:
        print(
            f"  Vivado exited with code {returncode} before rewriting {log_path}: "
            "the process ended abnormally before start-up completed"
        )
        return
    lines = text.splitlines()
    if any(line.startswith("ERROR:") for line in lines):
        return
    if vivado_log_ends_with_exit(text):
        return
    last = next((line for line in reversed(lines) if line.strip()), "")
    print(
        f"  Vivado exited with code {returncode} with no ERROR line and no 'Exiting Vivado' in "
        f"{log_path}: the process ended abnormally (killed from outside or crashed); "
        f"the log stops at: {last[:160]}"
    )


def vivado_log_ends_with_exit(text: str) -> bool:
    """Return True when the log's last line is the session's own ``Exiting Vivado``.

    In project mode ``wait_on_runs`` copies each child run's log into the parent
    log, child ``Exiting Vivado`` line included, and the parent keeps running and
    writing after it. The parent's own exit line is always the last one it writes.
    """
    lines = text.rstrip().splitlines()
    return bool(lines) and "Exiting Vivado at" in lines[-1]


def vivado_log_succeeded(text: str) -> bool:
    """Return True when the parent session logged ``** DONE`` and exited cleanly.

    Exploratory placement and phys-opt commands run inside Tcl ``catch`` blocks
    may still emit ``ERROR:`` lines before the step completes and prints
    ``** DONE``, so only ``ERROR:`` lines after the last ``** DONE`` fail here.
    """
    if not vivado_log_ends_with_exit(text):
        return False
    lines = text.rstrip().splitlines()
    body = lines[:-1]
    last_child_exit = max(
        (index for index, line in enumerate(body) if "Exiting Vivado at" in line),
        default=-1,
    )
    parent_tail = body[last_child_exit + 1 :]
    done_indices = [
        index for index, line in enumerate(parent_tail) if line.startswith("** DONE")
    ]
    if not done_indices:
        return False
    after_done = parent_tail[done_indices[-1] + 1 :]
    return not any(line.startswith("ERROR:") for line in after_done)


def _proc_state_and_ppid(pid: int) -> tuple[str, int] | None:
    """Return ``(state, ppid)`` from ``/proc/<pid>/stat``, or ``None``."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    rparen = stat.rfind(")")
    if rparen < 0:
        return None
    fields = stat[rparen + 2 :].split()
    return (fields[0], int(fields[1])) if len(fields) >= 2 else None


def _vivado_session_is_alive(
    process: subprocess.Popen[bytes], log_path: Path
) -> bool | None:
    """Return whether the parent Vivado session under ``process`` is still running.

    Returns ``None`` when ``process`` is not a live ``/proc`` child of this
    Python process (for example on Windows or in unit tests with fake
    launchers), so ``_wait_for_vivado`` falls back to the log exit marker.
    """
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or not Path("/proc").is_dir():
        return None
    root_info = _proc_state_and_ppid(pid)
    if root_info is None or root_info[1] != os.getpid():
        return None
    if root_info[0] == "Z":
        return False

    target_log = log_path.resolve()
    step_cwd = log_path.parent.resolve()
    seen: set[int] = set()
    queue = [pid]
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        info = _proc_state_and_ppid(current)
        if info is None or info[0] == "Z":
            continue
        try:
            for task_dir in Path(f"/proc/{current}/task").iterdir():
                children_text = (task_dir / "children").read_text()
                queue.extend(int(tok) for tok in children_text.split())
        except OSError:
            pass
        try:
            if (
                Path(f"/proc/{current}/exe").resolve().name == "vivado"
                and Path(f"/proc/{current}/cwd").resolve() == step_cwd
            ):
                return True
        except OSError:
            pass
        try:
            fd_dir = Path(f"/proc/{current}/fd")
            fdinfo_dir = Path(f"/proc/{current}/fdinfo")
            for fd_entry in fd_dir.iterdir():
                try:
                    if fd_entry.resolve() != target_log:
                        continue
                    fdinfo = (fdinfo_dir / fd_entry.name).read_text()
                except OSError:
                    continue
                flags = next(
                    (
                        int(line.split()[1], 8)
                        for line in fdinfo.splitlines()
                        if line.startswith("flags:")
                    ),
                    0,
                )
                if (flags & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR):
                    return True
        except OSError:
            pass
    return False


def _has_process_groups() -> bool:
    """Return whether a step can run in its own session and be signalled as a group."""
    return hasattr(os, "killpg")


def _install_vivado_handlers() -> dict[int, Any]:
    """Let the launcher cleanup paths handle a hangup or termination."""

    def hang_up(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)

    previous: dict[int, Any] = {}
    if _has_process_groups():
        # The step runs in its own session, so a hangup or termination aimed
        # at this build must be forwarded to it: turn them into an exception.
        try:
            for name in ("SIGHUP", "SIGTERM"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    previous[sig] = signal.signal(sig, hang_up)
        except ValueError:  # not the main thread
            pass
    return previous


def run_vivado_step(
    command: list[str], cwd: Path, env: Mapping[str, str] | None = None
) -> int:
    """Run one Vivado batch step and return its exit code.

    Vivado normally exits right after printing ``Exiting Vivado``. If the
    launcher process stays alive for ``VIVADO_EXIT_GRACE_S`` after that line, the
    step is judged by a ``** DONE`` output line (Vivado also echoes the script's
    own ``puts`` commands behind a ``#``, which do not count) and the launcher
    (with its process group, where the platform has groups) is terminated, so a
    stuck launcher cannot stall the whole build. Only the session's own exit line
    counts: it must be the last line of the log (see ``vivado_log_ends_with_exit``).
    """
    log_path = cwd / "vivado.log"
    if "-log" in command:
        log_path = cwd / command[command.index("-log") + 1]
    # Vivado rewrites its log at start-up; a log left by an earlier step must not
    # be mistaken for this step's.
    stale_log: str | None = None
    try:
        log_path.unlink(missing_ok=True)
    except OSError:
        # The old log could not be removed (it may still be held open). Keep its
        # text so that its markers do not count until Vivado has rewritten it.
        try:
            stale_log = log_path.read_text(errors="replace")
        except OSError:
            pass
    options: dict[str, Any] = {} if env is None else {"env": env}
    if _has_process_groups():
        options["start_new_session"] = True
    process = subprocess.Popen(command, cwd=cwd, **options)

    previous = _install_vivado_handlers()
    try:
        returncode = _wait_for_vivado(process, log_path, stale_log)
    except BaseException:
        # subprocess.run() kills its child on an interrupt; keep that behaviour.
        # A launcher that has not been reaped still owns its process id, so the
        # signal cannot reach anything else; a reaped one is left alone.
        if getattr(process, "returncode", None) is None:
            _signal_launcher(process, kill=True)
            process.wait()
        raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if returncode != 0:
        explain_silent_vivado_exit(log_path, returncode, stale_log)
    return returncode


def _signal_launcher(process: subprocess.Popen[bytes], kill: bool) -> None:
    """Terminate (or kill) the launcher, and its whole group where there are groups.

    The launcher spawns Vivado without exec, so on POSIX the step's own session
    is signalled; elsewhere only the launcher process is.
    """
    pid = getattr(process, "pid", None)
    if _has_process_groups() and isinstance(pid, int):
        sig = getattr(signal, "SIGKILL" if kill else "SIGTERM")
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            pass
        return
    if kill:
        process.kill()
    else:
        process.terminate()


def _wait_for_vivado(
    process: subprocess.Popen[bytes], log_path: Path, stale_log: str | None = None
) -> int:
    """Wait for a Vivado launcher, ending it once the parent session has exited.

    ``stale_log`` is the text of an earlier step's log that could not be removed;
    the log is ignored while it still reads the same.
    """
    watch = VivadoExitWatch()
    while True:
        try:
            return process.wait(timeout=VIVADO_POLL_S)
        except subprocess.TimeoutExpired:
            result = watch.check(process, log_path, stale_log)
            if result is not None:
                return result


def require_vcu118_config(work: Path) -> dict[str, Any]:
    """Check the synthesis settings against the current VCU118 design."""
    config = read_vcu118_netlist_config(work)
    if config is None:
        raise ValueError("Missing VCU118 synthesis metadata. Restart synthesis.")
    capacity = config.get("ddr_capacity_log2_bytes")
    if capacity is not None and capacity != board_ddr_capacity_log2_bytes(
        BOARD_DESIGN_DIR / "vcu118_ddr_bd.tcl"
    ):
        raise ValueError("VCU118 checkpoint conflicts with the board DDR map")
    return config


FINAL_REPORTS = tuple(f"final{suffix}" for suffix in STAGE_REPORTS) + (
    "final_drc.rpt",
    "final_bus_skew.rpt",
    "final_route_status.rpt",
)


def retire_image(work: Path, board: str) -> None:
    """Take the old image out of service before starting a new build."""
    image = work / f"{board}_frost.bit"
    companions = (
        image.with_suffix(".ltx"),
        image.with_suffix(".bit.json"),
        image.with_suffix(".complete.json"),
    )
    if image.is_file():
        previous = Path(tempfile.mkdtemp(prefix="previous-", dir=work))
        image.replace(previous / image.name)
        for path in companions:
            if path.is_file():
                path.replace(previous / path.name)
        for name in ("final.dcp", *FINAL_REPORTS):
            if (work / name).is_file():
                shutil.copy2(work / name, previous / name)
        print(f"Previous image saved in {previous}")
    else:
        for path in companions:
            path.unlink(missing_ok=True)


def image_input(work: Path, board: str) -> str:
    """Verify the completed final producer, including the synthesis settings."""
    require_board_gty_rx_eq(work, board)
    if board == "x3":
        if capture_x3_input_lineage(work, "final.dcp") is None:
            raise ValueError("Unqualified X3 final checkpoint")
        verify_stage(work, board, "post_place.dcp")
    else:
        require_vcu118_config(work)
        verify_stage(work, board, "final.dcp")
    return file_sha256(work / "final.dcp")


def generate_bitstream(
    script_dir: Path,
    board_name: str,
    vivado_path: str,
    build_dir: Path | None = None,
) -> bool:
    """Reopen and qualify the final design, publishing the programmer input last."""
    board_build = build_dir if build_dir is not None else script_dir / board_name
    main_work = board_build / "work"
    final_checkpoint = main_work / "final.dcp"
    try:
        digest = image_input(main_work, board_name)
        retire_image(main_work, board_name)
        print(f"Generating bitstream from {final_checkpoint}")
        worker = Path(tempfile.mkdtemp(prefix="work_bitstream_", dir=board_build))
        command = [
            vivado_path,
            "-mode",
            "batch",
            "-source",
            str(script_dir / "build_step.tcl"),
            "-nojournal",
            "-tclargs",
            board_name,
            "bitstream",
            "Default",
            str(final_checkpoint),
            "0",
        ]
        if run_vivado_step(command, worker) != 0:
            raise ValueError(f"Vivado failed. See {worker}")
        if image_input(main_work, board_name) != digest:
            raise ValueError("Final checkpoint changed during generation")
        image = worker / f"{board_name}_frost.bit"
        reports = [worker / name for name in FINAL_REPORTS]
        status = (worker / "image_status.txt").read_text().strip()
        if status == "probes":
            reports.append(image.with_suffix(".ltx"))
        elif status != "plain" or os.environ.get("FROST_DEBUG_ILA") == "1":
            raise ValueError("Missing image completion or debug probes")
        if not timing_met(extract_timing_from_report(worker / "final_timing.rpt")):
            raise ValueError("Final timing checks failed")
        gty_mode: str | None = None
        if board_name == "vcu118":
            config = require_vcu118_config(main_work)
            gty_mode = config["gty_rx_eq"] if board_has_gty(board_name) else None
            reports.append(
                write_vcu118_bitstream_metadata(
                    image,
                    vector=config["vector"],
                    vlen=config["vlen"],
                    vector_fp_lanes=config["vector_fp_lanes"],
                    cpu_clock_hz=config["cpu_clock_hz"],
                    gty_rx_eq=gty_mode,
                    fp_switches=config.get("fp_switches"),
                    rvy=config.get("rvy", False),
                    rvy_hybrid=config.get("rvy_hybrid", False),
                )
            )
        else:
            config = read_x3_netlist_config(main_work)
            if board_has_gty(board_name):
                gty_mode = config["gty_rx_eq"]
        products = [*reports, image]
        for path in products:
            if not path.is_file() or not path.stat().st_size:
                raise ValueError(f"Missing or empty output {path}")
        config_name = (
            X3_NETLIST_CONFIG_NAME if board_name == "x3" else VCU118_NETLIST_CONFIG_NAME
        )
        completion: dict[str, str | int] = {
            "board": board_name,
            "vector_fp_lanes": config["vector_fp_lanes"],
            "final.dcp": digest,
            config_name: file_sha256(main_work / config_name),
            **{path.name: file_sha256(path) for path in products},
        }
        if gty_mode is not None:
            completion["gty_rx_eq"] = gty_mode
        record = image.with_suffix(".complete.json")
        record.write_text(json.dumps(completion, indent=2) + "\n")
        for path in [*reports, record]:
            path.replace(main_work / path.name)
        record_reports(main_work, board_name, "final")
        image.replace(main_work / image.name)
        shutil.rmtree(worker, ignore_errors=True)
        print(f"Bitstream generated: {main_work / image.name}")
        return True
    except (ValueError, OSError) as error:
        print(f"Error: bitstream generation failed: {error}", file=sys.stderr)
        return False


# CLI


def main() -> None:
    """Run FPGA build."""
    build_start = time.monotonic()
    # The defaults the epilog quotes.
    jobs = DEFAULT_MAX_JOBS
    gate = X3_POST_PLACE_GATE_NS
    veto = X3_PLACE_CONGESTION_VETO_LEVEL_DEFAULT
    probes = X3_PLACE_QUICK_ROUTE_COUNT_DEFAULT
    parser = argparse.ArgumentParser(
        description="Build FROST FPGA bitstreams with Vivado",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Steps (in order):
  synth                       - Synthesize the design
  opt                         - Optimize the netlist
  place                       - Select a placement; full-rate X3 requires WNS
                                of {gate} ns or better and passing congestion checks
  post_place_physopt          - Physical optimization after placement (always
                                continues to route)
  route                       - Route with -tns_cleanup
  post_route_physopt          - Run physical optimization and retiming
  second_route                - Route without -tns_cleanup
  post_second_route_physopt   - Run final physical optimization; write final.dcp
                                and reports, then generate the bitstream

Behavior:
  * --jobs / -j limits simultaneous Vivado processes per build (default {jobs}).
    Use --jobs 1 for serial execution. Per-process thread counts are unchanged.
  * Full-rate X3 compares a guided placement with a conventional grid.
    --directives or --num-uncertainties selects the grid only and requires place.
    Full-rate grids also add the ExtraPostPlacementOpt/0.425 ns seed and
    LOW cell-bloat variants where their matching grid candidates are present.
  * Full-rate X3 requires WNS of {gate} ns or better and congestion below
    FROST_PLACE_CONGESTION_VETO_LEVEL (default {veto}). Missing evidence fails.
    FROST_PLACE_QUICK_ROUTE_COUNT (default {probes}) quick-routes up to that many
    passing candidates. Completed routes without congestion warnings rank first,
    then routed WNS and TNS decide. Set the count to 0 to rank by placed WNS.
    The build stops if no candidate qualifies.
  * FROST_PLACE_CELL_BLOAT=LOW/MEDIUM/HIGH spreads cells in the hierarchies
    selected by FROST_PLACE_CELL_BLOAT_CELLS (default *u_tomasulo/u_int_rs).
    Setting either variable, even empty, selects the grid only and disables
    automatic LOW variants. An empty FROST_PLACE_CELL_BLOAT applies no bloat.
  * X3 resumes require the saved placement gate, checkpoint bindings, and
    selection reports to match. Keep these files with the checkpoints.
    A zero-probe selection requires FROST_PLACE_QUICK_ROUTE_COUNT=0 on resume.
  * X3 includes the vector unit unless --no-vector omits it. A resume must give the
    same choice as the checkpoint, and such a build does not update the
    utilization table in fpga/README.md.
  * With --vector --vlen 512, FROST_VEC_MUL_LANES selects 4 or 8 integer
    multiply lanes. The default of 8 writes one register per beat.
  * Use 0 or 1 for the vector and floating-point synthesis switches.
    FROST_VECTOR_DOT4, FROST_ZFBFMIN, FROST_VECTOR_ZVFBFMIN,
    FROST_VECTOR_ZVFBFWMA, FROST_VECTOR_ZVFH, FROST_VEC_EARLY_LOAD,
    FROST_VEC_STRIDE_SPAN, FROST_VEC_FAST_TURN and FROST_VEC_SUM_UNIT default
    to 1 at every width. FROST_VECTOR_ZVVM_TILE, FROST_VECTOR_ZVVM_INT and
    FROST_VECTOR_ZVVM_BF16 default to 1 for vector builds at VLEN
    128, 256 and 512, and 0 elsewhere. Each enables the matrix vtype fields.
    FROST_VECTOR_ZVVM_STATE defaults to 0 and can request those fields alone.
    FROST_VEC_FP_ROLLING defaults to 1 on 256-bit and 512-bit vector
    targets and 0 elsewhere. FROST_DOT_FP_PAIR defaults to 1 on 256-bit
    and 512-bit vector targets with FROST_VECTOR_DOT4=1 and 0 elsewhere.
    FROST_VECTOR_BF16_ROLLING defaults to 1 on 256-bit and 512-bit vector
    targets with FROST_VECTOR_ZVFBFMIN=1 and 0 elsewhere. This setting
    controls the two-lane reader. Four lanes use FROST_VEC_FP_ROLLING.
    Synthesis stops if the Vivado fileset defines a switch differently.
    A resume must set the same values as the checkpoint. A value that this RTL
    does not read is refused. A build with a non-default value does not update
    the utilization table in fpga/README.md.
  * FROST_GTY_RX_EQ (or --gty-rx-eq) selects the NIC transceiver receive
    equalizer on boards with GTY IP: LPM (default, including unset/empty) or
    DFE (case-sensitive). The resolved mode is recorded in netlist_config.json
    or vcu118_netlist_config.json and verified before resume, fork, sweep,
    report promotion, and bitstream generation. A DFE X3 build does not update
    the utilization table in fpga/README.md.
  * X3 ignores --place-directive, --route-directive, and --second-route-directive.
    Use --directives for placement and --route-directives for both route stages.
    Router sweeps prefer passing setup, hold and pulse width before WNS/TNS.
    The --jobs limit also applies to IP synthesis.
  * Physical optimization runs serial directive sweeps and retiming, keeping
    timing improvements. X3's final stage also tries endpoint optimization.
    --physopt-directive is ignored.
  * Timing closure at route, post_route_physopt, or second_route skips the
    remaining stages and proceeds to the bitstream.
  * With --cpu-clock-div greater than 1, placement and routing each default to
    one RuntimeOptimized run. Explicit sweep options override those defaults.
    Divided-clock builds skip the full-rate congestion screen and default to
    no quick-route probes. They do not update the utilization table in
    fpga/README.md.

Examples:
  ./build.py x3                                    # Full build, tuned defaults
  ./build.py x3 --start-at place                   # Resume from post_opt checkpoint
  ./build.py x3 --start-at place --stop-after place \\
      --directives ExtraNetDelay_low ExtraTimingOpt --num-uncertainties 4
  ./build.py x3 --stop-after synth                 # Synth only
  ./build.py x3 --no-vector --stop-after synth     # Synth without the vector unit
  ./build.py x3 --synth-directive PerformanceOptimized  # Override the board default
  ./build.py x3 --start-at route                   # Requires post_place_physopt.dcp
  ./build.py x3 --start-at second_route            # Requires post_route_physopt.dcp
  ./build.py x3 --start-at bitstream               # Requires qualified final.dcp
""",
    )
    parser.add_argument(
        "board_name",
        nargs="?",
        default="x3",
        choices=list(BOARD_CONFIG),
        help="Target board (default: x3)",
    )
    start_steps = [*STEPS, "bitstream"]
    parser.add_argument(
        "--start-at",
        choices=start_steps,
        default="synth",
        help="Start at this step (default: synth); later steps require a saved "
        "checkpoint",
    )
    parser.add_argument(
        "--stop-after",
        choices=STEPS,
        help="Stop after this step (default: complete the build)",
    )
    parser.add_argument(
        "--build-dir",
        type=Path,
        help="Build directory (default: fpga/build/<board>); custom directories do "
        "not update the utilization table in fpga/README.md",
    )
    parser.add_argument(
        "--snapshot-physopt-from",
        type=Path,
        metavar="WORK",
        help="Copy a completed post-place phys-opt sweep from WORK into a new "
        "--build-dir. Requires --start-at route; the source may keep running "
        "(default: no snapshot).",
    )
    parser.add_argument(
        "--retiming",
        action="store_true",
        help="Enable synthesis retiming (default: off)",
    )
    parser.add_argument(
        "--vivado-path",
        default="vivado",
        help="Vivado executable (default: vivado from PATH)",
    )
    parser.add_argument(
        "--keep-temps",
        action="store_true",
        help="Keep temporary work directories (default: remove successful workers)",
    )
    parser.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=DEFAULT_MAX_JOBS,
        metavar="N",
        help="Concurrent Vivado processes per build; N must be positive "
        f"(default: {DEFAULT_MAX_JOBS}; 1 runs serially)",
    )
    parser.add_argument(
        "--synth-directive",
        choices=SYNTH_DIRECTIVES,
        default=None,
        help="Synthesis directive (default: board setting, AlternateRoutability on x3)",
    )
    parser.add_argument(
        "--opt-directive",
        choices=OPT_DIRECTIVES,
        default="Explore",
        help="Netlist optimization directive (default: Explore)",
    )
    parser.add_argument(
        "--place-directive",
        choices=PLACER_DIRECTIVES,
        default=None,
        help="Non-x3 placer directive (default: ExtraTimingOpt); ignored on x3, which "
        "uses --directives",
    )
    parser.add_argument(
        "--directives",
        nargs="+",
        choices=PLACER_DIRECTIVES,
        metavar="DIRECTIVE",
        help="Unique X3 grid directives (default: "
        f"{', '.join(X3_PLACER_SWEEP_DIRECTIVES)}). Requires place, disables "
        "guided placement, and keeps eligible extra seeds.",
    )
    parser.add_argument(
        "--num-uncertainties",
        type=int,
        metavar="N",
        help="X3 grid seed count at 50 ps spacing from "
        f"{X3_PLACE_BASELINE_UNCERTAINTY_NS:.3f} ns "
        f"(1-{X3_PLACE_MAX_SETUP_UNCERTAINTY_COUNT}; default: "
        f"{X3_PLACE_DEFAULT_SETUP_UNCERTAINTY_COUNT}). Requires place and "
        "disables guided placement.",
    )
    parser.add_argument(
        "--route-directive",
        choices=ALL_ROUTER_DIRECTIVES,
        default=None,
        help="Non-x3 first-route directive (default: AggressiveExplore); ignored on "
        "x3, which uses --route-directives",
    )
    parser.add_argument(
        "--second-route-directive",
        choices=ALL_ROUTER_DIRECTIVES,
        default="Explore",
        help="Non-x3 second-route directive (default: Explore); ignored on x3, which "
        "uses --route-directives",
    )
    parser.add_argument(
        "--route-directives",
        nargs="+",
        choices=ALL_ROUTER_DIRECTIVES,
        metavar="DIRECTIVE",
        help="X3 router directives for both route stages (default: "
        + ", ".join(ROUTER_SWEEP_DIRECTIVES)
        + "). Obeys --jobs.",
    )
    parser.add_argument(
        X3_DEBUG_ILA_OPTION,
        action="store_true",
        default=None,
        help="Add fetch debug probes at X3 synthesis (default: off). Resumes "
        "inherit the checkpoint setting and reject a conflicting request.",
    )
    parser.add_argument(
        "--cpu-clock-div",
        type=int,
        choices=CPU_CLOCK_DIV_CHOICES,
        default=1,
        metavar="N",
        help="Divide the x3 CPU clock of 322265625 Hz by N (default: 1). Larger values "
        "select the fast validation flow. When running the board, set "
        "FROST_CPU_CLK_HZ to the divided frequency.",
    )
    parser.add_argument(
        "--cpu-clock-hz",
        type=int,
        choices=sorted(
            {*VCU118_CPU_CLOCK_HZ_CHOICES, *VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES}
        ),
        default=None,
        metavar="HZ",
        help="VCU118 CPU clock, one of "
        + ", ".join(str(hz) for hz in VCU118_CPU_CLOCK_HZ_CHOICES)
        + f" without the vector unit (default: {VCU118_RVY_SCALAR_DEFAULT_CLOCK_FREQ}, "
        "or the rated 200000000 with --no-rvy), or with it one of "
        + ", ".join(str(hz) for hz in VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES)
        + f" (default: {VCU118_RVY_VECTOR_DEFAULT_CLOCK_FREQ}; fixed at "
        f"{VCU118_VECTOR_CLOCK_FREQ} with --no-rvy). "
        "It sets the board MMCM and the boot ROM's clock. When running "
        "the board, set FROST_CPU_CLK_HZ to it.",
    )
    parser.add_argument(
        "--perf-counters",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include mperf* profiling counters at synthesis (default: off). "
        "On resume, omit to inherit or specify the checkpoint setting.",
    )
    parser.add_argument(
        "--normal-fetch-lines",
        type=int,
        choices=(256, 512),
        default=256,
        help="X3 Normal-memory instruction-cache capacity in 32-byte lines (default: 256)",
    )
    parser.add_argument(
        "--misaligned-hw",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include hardware support for plain misaligned loads and stores to "
        "cached DDR at synthesis (default: on). Only vcu118 supports disabling it",
    )
    parser.add_argument(
        "--vector",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Include the vector unit (default VLEN 256 unless --vlen selects "
        "another, misa.V advertised) at synthesis "
        "(default: on, but off for vcu118 with --no-rvy). On vcu118 this places "
        f"the unit in SLR1 and, with --no-rvy, selects the {VCU118_VECTOR_CLOCK_FREQ} Hz "
        "CPU clock. --no-vector builds without the unit; resume x3 with the "
        "checkpoint's choice",
    )
    parser.add_argument(
        "--vlen",
        type=int,
        choices=VECTOR_VLENS,
        default=None,
        help="vcu118 --vector only: vector register length in bits "
        f"(default: {VCU118_VECTOR_VLEN})",
    )
    parser.add_argument(
        "--vector-fp-lanes",
        type=int,
        choices=(2, 4),
        help="Floating-point lanes in the vector unit (default 4 on x3, 2 on "
        "vcu118 --vector). VLEN 128 requires 2. Repeat a non-default choice "
        "when resuming x3.",
    )
    parser.add_argument(
        "--memory-link-stages",
        type=int,
        choices=VCU118_MEMORY_LINK_STAGES,
        default=None,
        help="vcu118 only: register stages on the links between the hart, the "
        "cluster memory and its AXI fabric at synthesis (default: 0, direct). "
        "On resume, omit to inherit or specify the checkpoint setting.",
    )
    parser.add_argument(
        "--split-cluster-slr1",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="vcu118 only: place the coherent home, L2 and DMA ingress in SLR1 "
        "and check every SLR crossing after placement (default: off). Needs "
        f"--memory-link-stages {VCU118_SPLIT_MIN_LINK_STAGES} or more. "
        "On resume, omit to inherit or specify the checkpoint setting.",
    )
    parser.add_argument(
        "--gty-rx-eq",
        choices=GTY_RX_EQ_MODES,
        default=None,
        help="Boards with GTY IP: NIC receive equalizer mode (LPM or DFE; "
        f"default: {GTY_RX_EQ_ENV} or {GTY_RX_EQ_DEFAULT}). Must match "
        f"{GTY_RX_EQ_ENV} if both are set and match the checkpoint on resume.",
    )
    parser.add_argument(
        "--rvy",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Build the RVY (CHERI capability) design: synthesis defines "
        "FROST_RVY=1 (default: on). --no-rvy builds the design without RVY, at "
        "the board's rated clock",
    )
    parser.add_argument(
        "--rvy-hybrid",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Give the RVY design Zyhybrid: synthesis also defines "
        "FROST_RVY_HYBRID=1, and the BRAM program is the integer build with RV64Y "
        "predecode images (the design leaves reset in Integer Pointer Mode) "
        "(default: on with RVY). --no-rvy-hybrid builds the purecap-only design, "
        "whose BRAM program needs the RVY LLVM (FROST_RVY_LLVM)",
    )
    parser.add_argument(
        "--bram-program",
        choices=BRAM_PROGRAM_BUILDS,
        default=None,
        help="Build of the program that initialises the BRAM (bootrom on vcu118, "
        "hello_world on x3). Default: purecap with --rvy --no-rvy-hybrid, "
        "integer otherwise; the other pairing is refused",
    )
    parser.add_argument(
        "--physopt-directive",
        choices=PHYS_OPT_DIRECTIVES,
        default="AggressiveExplore",
        help="Ignored; physical optimization uses directive sweeps and retiming",
    )
    args = parser.parse_args()

    if os.environ.get("FROST_CPU_BASE_CLK_HZ"):
        parser.error(
            "FROST_CPU_BASE_CLK_HZ is no longer supported; X3 uses 322265625 Hz. "
            "Unset it and use --cpu-clock-div for a divided-clock build."
        )
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    if args.snapshot_physopt_from is not None and args.board_name != "x3":
        parser.error("--snapshot-physopt-from requires x3")
    if args.snapshot_physopt_from is not None and (
        args.build_dir is None or args.start_at != "route"
    ):
        parser.error(
            "--snapshot-physopt-from requires --build-dir and --start-at route"
        )
    if args.build_dir is not None:
        args.build_dir = args.build_dir.resolve()

    board_name = args.board_name
    if board_name != "x3" and args.normal_fetch_lines != 256:
        parser.error("--normal-fetch-lines is only supported for x3")
    os.environ["FROST_NORMAL_FETCH_LINES"] = str(args.normal_fetch_lines)
    gty_rx_eq: str | None = None
    if board_has_gty(board_name):
        try:
            gty_rx_eq = selected_gty_rx_eq(os.environ, cli_value=args.gty_rx_eq)
        except ValueError as error:
            parser.error(str(error))
        os.environ[GTY_RX_EQ_ENV] = gty_rx_eq
    elif args.gty_rx_eq is not None:
        parser.error("--gty-rx-eq is only supported for boards with a GTY transceiver")
    script_dir = Path(__file__).parent.resolve()
    board_build = args.build_dir or script_dir / board_name
    main_work = board_build / "work"
    if board_name == "vcu118" and args.start_at != "synth":
        try:
            netlist_cfg = require_vcu118_config(main_work)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        if args.vector is not None and args.vector != netlist_cfg["vector"]:
            parser.error(
                "--vector setting conflicts with the synthesized VCU118 checkpoint"
            )
        if args.vector_fp_lanes not in (None, netlist_cfg["vector_fp_lanes"]):
            parser.error(
                "--vector-fp-lanes conflicts with the synthesized VCU118 checkpoint"
            )
        args.vector_fp_lanes = netlist_cfg["vector_fp_lanes"] or None
        if args.vlen is not None and args.vlen != netlist_cfg["vlen"]:
            parser.error(
                f"--vlen {args.vlen} conflicts with synthesized VCU118 VLEN {netlist_cfg['vlen']}"
            )
        if (
            args.misaligned_hw is not None
            and args.misaligned_hw != netlist_cfg["misaligned_hw"]
        ):
            parser.error(
                "--misaligned-hw setting conflicts with the synthesized VCU118 checkpoint"
            )
        if args.perf_counters is not None:
            if "perf_counters" not in netlist_cfg:
                parser.error("VCU118 checkpoint does not record --perf-counters")
            if args.perf_counters != netlist_cfg["perf_counters"]:
                parser.error(
                    "--perf-counters setting conflicts with the VCU118 checkpoint"
                )
        if "perf_counters" in netlist_cfg:
            args.perf_counters = bool(netlist_cfg["perf_counters"])
        link_stages = netlist_cfg.get("memory_link_stages", 0)
        if args.memory_link_stages not in (None, link_stages):
            parser.error(
                f"--memory-link-stages {args.memory_link_stages} conflicts with the "
                f"synthesized VCU118 checkpoint, which has {link_stages}"
            )
        split_cluster = netlist_cfg.get("split_cluster_slr1", False)
        if args.split_cluster_slr1 not in (None, split_cluster):
            parser.error(
                "--split-cluster-slr1 setting conflicts with the synthesized VCU118 "
                "checkpoint"
            )
        rvy = netlist_cfg.get("rvy", False)
        rvy_hybrid = netlist_cfg.get("rvy_hybrid", False)
        if args.rvy not in (None, rvy) or args.rvy_hybrid not in (None, rvy_hybrid):
            parser.error(
                "--rvy or --rvy-hybrid setting conflicts with the synthesized VCU118 "
                "checkpoint"
            )
        args.rvy, args.rvy_hybrid = rvy, rvy_hybrid
        try:
            resumed_fp_switches = selected_fp_switches(
                os.environ,
                vector=netlist_cfg["vector"],
                vlen=netlist_cfg["vlen"] or VCU118_VECTOR_VLEN,
            )
            require_fp_switches(netlist_cfg, resumed_fp_switches)
            if gty_rx_eq is not None:
                require_gty_rx_eq(netlist_cfg, gty_rx_eq)
        except ValueError as error:
            parser.error(
                f"cannot resume VCU118: {error}. "
                "Use the checkpoint's configuration or restart synthesis."
            )
        if args.cpu_clock_hz not in (None, netlist_cfg["cpu_clock_hz"]):
            parser.error(
                f"--cpu-clock-hz {args.cpu_clock_hz} conflicts with the "
                "synthesized VCU118 checkpoint, which has "
                f"{netlist_cfg['cpu_clock_hz']}"
            )
        args.cpu_clock_hz = netlist_cfg["cpu_clock_hz"]
        args.vector = netlist_cfg["vector"]
        args.vlen = netlist_cfg["vlen"] or None
        args.misaligned_hw = netlist_cfg["misaligned_hw"]
        args.memory_link_stages = link_stages
        args.split_cluster_slr1 = split_cluster
    # A VCU118 build that starts from a checkpoint has its design from above.
    resolve_design_defaults(args)
    if args.misaligned_hw is None:
        args.misaligned_hw = True
    if args.cpu_clock_div != 1 and board_name != "x3":
        parser.error("--cpu-clock-div is only supported for x3")
    os.environ["FROST_CPU_CLK_DIV"] = str(args.cpu_clock_div)
    os.environ["FROST_JOBS"] = str(args.jobs)
    vcu118_vector = board_name == "vcu118" and bool(args.vector)
    # Zyhybrid is an extension of the RVY design.
    if args.rvy_hybrid and not args.rvy:
        parser.error("--rvy-hybrid needs --rvy: Zyhybrid extends the RVY design")
    if board_name == "vcu118":
        os.environ["FROST_MISALIGNED_HW"] = "1" if args.misaligned_hw else "0"
        os.environ["FROST_VECTOR"] = "1" if vcu118_vector else "0"
    elif not args.misaligned_hw:
        parser.error("--no-misaligned-hw is only supported for vcu118")
    elif board_name == "x3":
        os.environ["FROST_VECTOR"] = "0" if args.vector is False else "1"
    if board_name == "vcu118":
        if args.vlen is not None and not vcu118_vector:
            parser.error("--vlen needs --vector")
        vcu118_vlen = args.vlen or VCU118_VECTOR_VLEN
        os.environ["FROST_VLEN"] = str(vcu118_vlen)
    elif args.vlen is not None and board_name == "x3":
        parser.error("X3 vector builds use a fixed length of 256 bits.")
    elif args.vlen is not None:
        parser.error("--vlen is only supported for vcu118")
    else:
        vcu118_vlen = VCU118_VECTOR_VLEN
    target_vector = (
        vcu118_vector if board_name == "vcu118" else (args.vector is not False)
    )
    target_vlen = vcu118_vlen if board_name == "vcu118" else 256
    if args.vector_fp_lanes is not None and not target_vector:
        parser.error("--vector-fp-lanes requires the vector unit")
    if args.vector_fp_lanes == 4 and target_vlen == 128:
        parser.error("VLEN 128 requires --vector-fp-lanes 2")
    vector_fp_lanes = args.vector_fp_lanes or (4 if board_name == "x3" else 2)
    if target_vector:
        os.environ["FROST_VECTOR_FP_LANES"] = str(vector_fp_lanes)
    else:
        os.environ.pop("FROST_VECTOR_FP_LANES", None)
    default_fp_switches = selected_fp_switches(
        {}, vector=target_vector, vlen=target_vlen
    )
    try:
        fp_switches = selected_fp_switches(
            os.environ, vector=target_vector, vlen=target_vlen
        )
        require_rtl_reads_fp_switches(fp_switches)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if MUL_LANES_ENV in os.environ and MUL_LANES_ENV not in fp_switches:
        parser.error(f"{MUL_LANES_ENV} requires --vector --vlen 512")
    memory_link_stages = args.memory_link_stages or 0
    if board_name != "vcu118" and memory_link_stages:
        parser.error("--memory-link-stages is only supported for vcu118")
    if board_name != "vcu118" and args.split_cluster_slr1:
        parser.error("--split-cluster-slr1 is only supported for vcu118")
    if args.split_cluster_slr1 and memory_link_stages < VCU118_SPLIT_MIN_LINK_STAGES:
        parser.error(
            "--split-cluster-slr1 needs --memory-link-stages "
            f"{VCU118_SPLIT_MIN_LINK_STAGES} or more"
        )
    os.environ["FROST_MEMORY_LINK_STAGES"] = str(memory_link_stages)
    os.environ["FROST_SPLIT_CLUSTER_SLR1"] = "1" if args.split_cluster_slr1 else "0"
    if args.debug_ila and board_name != "x3":
        parser.error(f"{X3_DEBUG_ILA_OPTION} is only supported for x3")
    start_idx = start_steps.index(args.start_at)
    steps_to_run = STEPS[start_idx:]
    if args.stop_after is not None:
        if args.start_at == "bitstream":
            parser.error("--start-at bitstream cannot be combined with --stop-after")
        stop_idx = STEPS.index(args.stop_after)
        if stop_idx < start_idx:
            parser.error("--stop-after cannot precede --start-at")
        steps_to_run = STEPS[start_idx : stop_idx + 1]

    if args.num_uncertainties is not None and not (
        1 <= args.num_uncertainties <= X3_PLACE_MAX_SETUP_UNCERTAINTY_COUNT
    ):
        parser.error(
            f"--num-uncertainties must be between 1 and "
            f"{X3_PLACE_MAX_SETUP_UNCERTAINTY_COUNT}"
        )

    placer_sweep_overridden = (
        args.directives is not None or args.num_uncertainties is not None
    )
    if placer_sweep_overridden:
        if board_name != "x3":
            parser.error("placer sweep overrides are only valid for x3")
        if "place" not in steps_to_run:
            parser.error("placer sweep overrides require a run that includes place")
        if args.place_directive is not None:
            parser.error(
                "placer sweep overrides cannot be combined with --place-directive"
            )

    if args.directives is not None and len(args.directives) != len(
        set(args.directives)
    ):
        parser.error("--directives must not contain duplicate values")

    # The board's AXI memory map is authoritative for physical DDR capacity.
    try:
        board_ddr_log2 = board_ddr_capacity_log2_bytes(
            BOARD_DESIGN_DIR / f"{board_name}_ddr_bd.tcl"
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    inherited_ddr_log2 = os.environ.get("FROST_DDR_CAPACITY_LOG2_BYTES")
    if inherited_ddr_log2 is not None and inherited_ddr_log2 != str(board_ddr_log2):
        parser.error("FROST_DDR_CAPACITY_LOG2_BYTES conflicts with the board DDR map")
    os.environ["FROST_DDR_CAPACITY_LOG2_BYTES"] = str(board_ddr_log2)

    # Validate the source checkpoint before copying it into a forked directory,
    # then re-read the verified destination copy even if the producer keeps running.
    if args.snapshot_physopt_from is not None:
        source_config = require_x3_netlist_configuration(
            args.snapshot_physopt_from,
            args.cpu_clock_div,
            board_ddr_log2,
            args.normal_fetch_lines,
            perf_counters=args.perf_counters,
            vector=args.vector is not False,
            vector_fp_lanes=vector_fp_lanes,
            fp_switches=fp_switches,
            gty_rx_eq=gty_rx_eq,
            rvy=bool(args.rvy),
            rvy_hybrid=bool(args.rvy_hybrid),
        )
        if source_config is None:
            sys.exit(1)
        if args.debug_ila and not source_config["debug_ila"]:
            parser.error("--debug-ila requires a checkpoint built with --debug-ila")
        if not snapshot_x3_physopt(
            args.snapshot_physopt_from, board_build, gty_rx_eq=gty_rx_eq
        ):
            sys.exit(1)
    if board_name == "x3" and args.start_at != "synth":
        config = require_x3_netlist_configuration(
            main_work,
            args.cpu_clock_div,
            board_ddr_log2,
            args.normal_fetch_lines,
            perf_counters=args.perf_counters,
            vector=args.vector is not False,
            vector_fp_lanes=vector_fp_lanes,
            fp_switches=fp_switches,
            gty_rx_eq=gty_rx_eq,
            rvy=bool(args.rvy),
            rvy_hybrid=bool(args.rvy_hybrid),
        )
        if config is None:
            sys.exit(1)
        if args.debug_ila and not config["debug_ila"]:
            parser.error("--debug-ila requires a checkpoint built with --debug-ila")
        args.debug_ila = config["debug_ila"]
        args.perf_counters = bool(config["perf_counters"])
    os.environ["FROST_DEBUG_ILA"] = "1" if args.debug_ila else "0"
    os.environ["FROST_PERF_COUNTERS"] = "1" if args.perf_counters else "0"

    if args.cpu_clock_hz is not None and board_name != "vcu118":
        parser.error("--cpu-clock-hz is only supported for vcu118")
    if board_name == "vcu118":
        # A checkpoint's clock is its record's, checked when it was synthesized.
        if (
            vcu118_vector
            and args.cpu_clock_hz is not None
            and args.start_at == "synth"
            and not args.rvy
        ):
            parser.error(
                "--cpu-clock-hz is for the scalar build; the vector build's CPU "
                f"clock is fixed at {VCU118_VECTOR_CLOCK_FREQ} Hz without --rvy"
            )
        # The CLI, or the netlist record it starts from, is authoritative: at
        # the rated clock the variable is unset, so synthesis, the block design
        # and the final clock check are exactly the rated build's.
        vcu118_rated_freq = (
            VCU118_VECTOR_CLOCK_FREQ if vcu118_vector else VCU118_SCALAR_CLOCK_FREQ
        )
        try:
            vcu118_clock_freq = resolve_vcu118_cpu_clock(
                args.cpu_clock_hz,
                vcu118_rated_freq,
                os.environ,
                VCU118_RVY_VECTOR_CLOCK_HZ_CHOICES
                if vcu118_vector
                else VCU118_CPU_CLOCK_HZ_CHOICES,
            )
        except ValueError as error:
            parser.error(str(error))
        if vcu118_clock_freq == vcu118_rated_freq:
            os.environ.pop(VCU118_CPU_CLOCK_ENV, None)
        else:
            os.environ[VCU118_CPU_CLOCK_ENV] = str(vcu118_clock_freq)

    build_options = {"build_dir": args.build_dir} if args.build_dir is not None else {}
    if args.start_at == "bitstream":
        if not generate_bitstream(
            script_dir,
            board_name,
            args.vivado_path,
            **build_options,
        ):
            sys.exit(1)
        return

    place_sweep_directives = args.directives or X3_PLACER_SWEEP_DIRECTIVES
    place_uncertainty_count = (
        args.num_uncertainties
        if args.num_uncertainties is not None
        else X3_PLACE_DEFAULT_SETUP_UNCERTAINTY_COUNT
    )
    place_setup_uncertainties_ns = make_x3_place_setup_uncertainties_ns(
        place_uncertainty_count
    )
    project_root = script_dir.parent.parent

    board_config = BOARD_CONFIG[board_name]
    clock_freq = (
        VCU118_VECTOR_CLOCK_FREQ if vcu118_vector else board_config["clock_freq"]
    )
    is_ultrascale = board_config["is_ultrascale"]
    route_sweep_directives = resolve_x3_route_sweep_directives(args.route_directives)
    functional_policy = resolve_functional_build_policy(
        args.cpu_clock_div,
        clock_freq,
        place_sweep_directives,
        place_uncertainty_count,
        placer_sweep_overridden,
        route_sweep_directives,
        args.route_directives is not None,
        perf_counters=args.perf_counters,
    )
    clock_freq = functional_policy.clock_freq
    rated_clock_freq = clock_freq
    if board_name == "vcu118":
        clock_freq = vcu118_clock_freq
    place_sweep_directives = functional_policy.place_directives
    place_uncertainty_count = functional_policy.place_uncertainty_count
    place_setup_uncertainties_ns = make_x3_place_setup_uncertainties_ns(
        place_uncertainty_count
    )
    route_sweep_directives = functional_policy.route_directives
    use_default_x3_place = (
        board_name == "x3"
        and functional_policy.cpu_clock_div == 1
        and not placer_sweep_overridden
        and not any(
            name in os.environ
            for name in ("FROST_PLACE_CELL_BLOAT", "FROST_PLACE_CELL_BLOAT_CELLS")
        )
    )
    # The CLI, or the VCU118 netlist record a build starts from, is
    # authoritative for RVY and for the BRAM program built for it:
    # synthesis reads FROST_RVY and the software build reads FROST_PURECAP, and
    # an inherited value that disagrees is refused, not overridden, because it
    # names a different design.
    try:
        bram_program = resolve_bram_program_build(
            bool(args.rvy), args.bram_program, os.environ, bool(args.rvy_hybrid)
        )
    except ValueError as error:
        parser.error(str(error))
    if args.rvy:
        os.environ["FROST_RVY"] = "1"
    else:
        # build_step.tcl defines FROST_RVY only for the value 1; the design
        # is RVY whenever the macro is defined at all.
        os.environ.pop("FROST_RVY", None)
    # The same for FROST_RVY_HYBRID: defined only as 1, for --rvy-hybrid.
    if args.rvy_hybrid:
        os.environ["FROST_RVY_HYBRID"] = "1"
    else:
        os.environ.pop("FROST_RVY_HYBRID", None)
    os.environ["FROST_PURECAP"] = "1" if bram_program == "purecap" else "0"
    if functional_policy.cpu_clock_div != 1:
        # The Vivado steps (synthesis generic, block-design clock rates) and
        # the quick-route probe count read the environment.
        if functional_policy.quick_route_count is not None:
            os.environ.setdefault(
                "FROST_PLACE_QUICK_ROUTE_COUNT",
                str(functional_policy.quick_route_count),
            )
    if board_name == "x3":
        try:
            x3_congestion_veto_level()
            x3_quick_route_count()
        except ValueError as error:
            parser.error(str(error))
        place_directive = "Guided+Sweep" if use_default_x3_place else "Sweep"
        route_directive = "Sweep"
        second_route_directive = "Sweep"
    else:
        place_directive = args.place_directive or "ExtraTimingOpt"
        route_directive = args.route_directive or (
            VCU118_VECTOR_ROUTE_DIRECTIVE if vcu118_vector else "AggressiveExplore"
        )
        second_route_directive = args.second_route_directive

    # build_step.tcl runs the phys-opt sweeps itself; ``Sweep`` only labels their
    # banners and work directories.
    step_directives = {
        "synth": args.synth_directive or board_config["synth_directive"],
        "opt": args.opt_directive,
        "place": place_directive,
        "post_place_physopt": "Sweep",
        "route": route_directive,
        "post_route_physopt": "Sweep",
        "second_route": second_route_directive,
        "post_second_route_physopt": "Sweep",
    }

    print(f"\n{'#' * 70}")
    print(f"# FROST FPGA Build — {board_name.upper()}")
    print(f"# Clock: {clock_freq:,} Hz")
    if functional_policy.cpu_clock_div != 1:
        print(
            f"# Functional-validation build: CPU clock divided by "
            f"{functional_policy.cpu_clock_div} (CPU_CLK_DIV generic); run the "
            f"board with FROST_CPU_CLK_HZ={clock_freq}"
        )
    if clock_freq != rated_clock_freq and board_name == "vcu118":
        relation = "below" if clock_freq < rated_clock_freq else "above"
        print(
            f"# VCU118 CPU clock {relation} the rated {rated_clock_freq:,} Hz (CPU_CLK_HZ "
            f"generic); run the board with FROST_CPU_CLK_HZ={clock_freq}"
        )
    if functional_policy.perf_counters:
        print("# Profiling counters included (PERF_COUNTERS generic)")
    if board_name == "x3" and args.vector is False:
        print("# Vector unit omitted (--no-vector)")
    if target_vector:
        print(f"# Vector floating-point lanes: {vector_fp_lanes}")
    if fp_switches != default_fp_switches:
        print(
            "# Vector and floating-point switches: "
            + " ".join(
                f"{name}={value}"
                for name, value in fp_switches.items()
                if value != default_fp_switches[name]
            )
        )
    if gty_rx_eq is not None and gty_rx_eq != GTY_RX_EQ_DEFAULT:
        print(f"# GTY RX equalization: {gty_rx_eq} ({GTY_RX_EQ_ENV})")
    if "synth" not in steps_to_run:
        if args.rvy or args.bram_program is not None:
            print(
                "# Note: RVY and the BRAM program follow the checkpoint's "
                "netlist; --rvy and --bram-program take effect at synthesis"
            )
    elif args.rvy:
        print(
            f"# RVY design (FROST_RVY=1 define); BRAM program: {bram_program}, "
            "RV64Y predecode images"
        )
    if os.environ["FROST_DEBUG_ILA"] == "1":
        print("# Fetch ILA: FROST_DEBUG_FETCH_ILA mirrors + one ILA on main_clock")
    if vcu118_vector:
        vlen_hint = (
            f" --vlen {vcu118_vlen}" if vcu118_vlen != VCU118_VECTOR_VLEN else ""
        )
        print(
            f"# Vector unit included (VLEN {vcu118_vlen}, misa.V advertised, "
            f"SLR1 pblock); load software with --vector{vlen_hint} or "
            f"FROST_CPU_CLK_HZ={clock_freq}"
        )
    if vcu118_vector and "synth" not in steps_to_run:
        print(
            "# Note: --vector takes effect at synthesis and selects the SLR1 "
            "floorplan on opt/place and vector routing/phys-opt settings; "
            "match the checkpoint's synthesis option"
        )
    if memory_link_stages:
        print(
            f"# Cluster memory links: {memory_link_stages} register stage(s) "
            "(MEMORY_LINK_STAGES generic)"
        )
    if args.split_cluster_slr1:
        print(
            "# Cluster memory in SLR1; hart, memory fabric, SoC and DDR controller "
            "in SLR2"
        )
    print(f"# UltraScale: {'Yes' if is_ultrascale else 'No'}")
    directives_summary = [
        f"{s}={d}" for s, d in step_directives.items() if d != "Default"
    ]
    if directives_summary:
        print(f"# Directives: {', '.join(directives_summary)}")
    print(f"# Vivado concurrency: up to {args.jobs} jobs at a time (--jobs)")
    if use_default_x3_place and "place" in steps_to_run:
        print("# X3 placement: fresh ExtraNetDelay_high/0.325 reference at X1Y9,")
        print(
            "#   MEDIUM cell bloat on the integer RS and memory-RS source-2 operand cells,"
        )
        print(
            "#   then measured local floorplan constraints and a final Quick placement;"
        )
        print("#   verify unchanged post_place.dcp in a separate Vivado process.")
        print(
            "#   Compare it with the conventional grid under congestion and route-probe selection."
        )
    elif board_name == "x3" and "place" in steps_to_run:
        sweep_source = "custom" if placer_sweep_overridden else "default"
        print(
            f"# X3 placer sweep ({sweep_source}): "
            f"{len(place_sweep_directives)} directives x "
            f"{len(place_setup_uncertainties_ns)} uncertainties = "
            f"{len(place_sweep_directives) * len(place_setup_uncertainties_ns)} "
            "grid jobs; qualified extra seeds are added at launch"
        )
        print(f"#   {', '.join(place_sweep_directives)}")
        print(
            "#   setup uncertainties (ns): "
            + ", ".join(f"{value:.3f}" for value in place_setup_uncertainties_ns)
        )
    if board_name == "x3" and args.place_directive is not None:
        print(
            "# Note: --place-directive is ignored for x3; "
            "use --directives to customize the placer sweep."
        )
    if (
        board_name == "x3"
        and args.route_directive is not None
        and args.route_directive != "AggressiveExplore"
    ):
        print(
            "# Note: --route-directive is ignored for x3; "
            "use --route-directives to restrict the router sweep."
        )
    if board_name == "x3" and args.second_route_directive != "Explore":
        print(
            "# Note: --second-route-directive is ignored for x3; "
            "use --route-directives to restrict the router sweep."
        )
    if board_name == "x3" and route_sweep_directives != ROUTER_SWEEP_DIRECTIVES:
        print(f"# X3 router sweep (custom): {', '.join(route_sweep_directives)}")
    print(f"{'#' * 70}")

    # Validate the resume inputs before retiring the current image.
    required_checkpoint = STEP_REQUIRES_CHECKPOINT[args.start_at]
    if required_checkpoint:
        checkpoint_path = main_work / required_checkpoint
        if not checkpoint_path.is_file():
            print(f"\nError: Cannot start at '{args.start_at}'")
            print(f"Required checkpoint not found: {checkpoint_path}")
            sys.exit(1)
        x3_downstream_resume = board_name == "x3" and start_idx > STEPS.index("place")
        ancestor = "post_place.dcp" if x3_downstream_resume else required_checkpoint
        try:
            verify_stage(main_work, board_name, ancestor)
        except (OSError, ValueError) as error:
            parser.error(f"Cannot verify checkpoint ancestry: {error}")
        if (
            x3_downstream_resume
            and capture_x3_input_lineage(main_work, required_checkpoint) is None
        ):
            sys.exit(1)
        if (
            args.start_at == "place"
            and use_default_x3_place
            and not require_x3_default_place_input(main_work)
        ):
            sys.exit(1)
        print(f"Starting from checkpoint: {checkpoint_path}")

    # Starting a build takes the current image out of service even if the
    # software compile or a Vivado step fails.
    if main_work.is_dir() and args.snapshot_physopt_from is None:
        retire_image(main_work, board_name)
    if args.build_dir is not None:
        print(f"Build directory: {board_build}")
    software_mem_dir = main_work / "hello_world"

    # A synthesis start needs fresh board-local BRAM contents.
    bram_app_name = "bootrom" if board_name == "vcu118" else "hello_world"
    if args.start_at == "synth":
        if not compile_hello_world(
            project_root, software_mem_dir, clock_freq, app_name=bram_app_name
        ):
            print(f"Error: Failed to compile {bram_app_name}", file=sys.stderr)
            sys.exit(1)
    else:
        print(
            f"Skipping hello_world compile because build starts at "
            f"'{args.start_at}'; BRAM contents are already in the checkpoint."
        )

    print(f"\nSteps to run: {' -> '.join(steps_to_run)}")

    final_produced = False
    bitstream_generated = False
    last_report_prefix = None
    for step in steps_to_run:
        directive = step_directives[step]
        retiming = args.retiming if step == "synth" else False

        if (
            board_name == "x3"
            and step == "post_place_physopt"
            and "place" in steps_to_run
        ):
            try:
                verify_stage(main_work, board_name, "post_place.dcp")
            except (OSError, ValueError) as error:
                print(
                    f"Error: cannot verify placement ancestry: {error}. Restart synthesis."
                )
                sys.exit(1)
        if (
            board_name == "x3"
            and step in STEPS[STEPS.index("place") + 1 :]
            and not require_x3_post_place_gate(main_work)
        ):
            sys.exit(1)

        if use_default_x3_place and step == "place":
            success, wns, actual_prefix = run_x3_default_place(
                script_dir,
                args.vivado_path,
                max_jobs=args.jobs,
                keep_temps=args.keep_temps,
                **build_options,
            )
        elif board_name == "x3" and step == "place":
            success, wns, actual_prefix = run_x3_step_directive_sweep(
                script_dir,
                step,
                place_sweep_directives,
                "placer",
                args.vivado_path,
                keep_temps=args.keep_temps,
                setup_uncertainties_ns=place_setup_uncertainties_ns,
                include_extra_seeds=functional_policy.include_extra_seeds,
                max_jobs=args.jobs,
                **build_options,
            )
        elif board_name == "x3" and step in {"route", "second_route"}:
            success, wns, actual_prefix = run_x3_step_directive_sweep(
                script_dir,
                step,
                route_sweep_directives,
                "router",
                args.vivado_path,
                keep_temps=args.keep_temps,
                max_jobs=args.jobs,
                **build_options,
            )
        else:
            success, wns, actual_prefix = run_step(
                script_dir,
                board_name,
                step,
                directive,
                args.vivado_path,
                software_mem_dir=software_mem_dir if step == "synth" else None,
                retiming=retiming,
                keep_temps=args.keep_temps,
                **build_options,
            )
        if not success:
            print(f"\nError: Step '{step}' failed!")
            sys.exit(1)

        last_report_prefix = actual_prefix
        if actual_prefix == "final":
            final_produced = True

        # Route-stage closure skips directly to bitstream generation.
        if step in FINAL_ELIGIBLE_STEPS and actual_prefix == "final":
            remaining = steps_to_run[steps_to_run.index(step) + 1 :]
            if remaining:
                print(
                    f"\nTiming met at {step}; skipping the remaining stages: "
                    f"{', '.join(remaining)}"
                )
            break

    if final_produced:
        if not generate_bitstream(
            script_dir, board_name, args.vivado_path, **build_options
        ):
            sys.exit(1)
        bitstream_generated = True

    # Only the active reference X3 build may refresh the table.
    from extract_timing_and_util_summary import (
        collect_all_board_utilization,
        update_readme_utilization,
    )

    reference_netlist = board_name == "x3" and is_reference_x3_netlist(main_work)
    # The table records the reference design: an RVY design or a VCU118 clock
    # below the rated one is not it.
    reference_netlist = (
        reference_netlist and not args.rvy and clock_freq == rated_clock_freq
    )
    if functional_policy.update_readme and args.build_dir is None and reference_netlist:
        all_util = collect_all_board_utilization(
            script_dir,
            stage_overrides={board_name: last_report_prefix}
            if last_report_prefix
            else None,
        )
        if all_util and not update_readme_utilization(script_dir, all_util):
            print(
                "Error: Could not update the FPGA utilization table.", file=sys.stderr
            )
            sys.exit(1)
    else:
        print(
            "\nfpga/README.md utilization table not updated: it tracks only full-rate "
            "builds in the default build directory whose netlist_config.json "
            "records the reference configuration."
        )

    # Summarize the last completed step, including partial/resumed runs.
    print(f"\n{'#' * 70}")
    print("# BUILD COMPLETE!")
    print(f"{'#' * 70}")
    wall = int(time.monotonic() - build_start)
    print(
        f"\nBuild wall time: {wall // 3600}h {wall % 3600 // 60:02d}m {wall % 60:02d}s"
    )

    if last_report_prefix:
        last_timing_rpt = main_work / f"{last_report_prefix}_timing.rpt"
        if last_timing_rpt.exists():
            timing = extract_timing_from_report(last_timing_rpt)
            if timing.get("wns_ns") is not None:
                failing = timing.get("failing_endpoints", 0)
                total = timing.get("total_endpoints", 0)
                print(f"\nTiming (after {last_report_prefix}):")
                print(f"  WNS: {timing['wns_ns']:.3f} ns")
                print(f"  TNS: {timing['tns_ns']:.3f} ns")
                print(f"  Failing endpoints: {failing}/{total}")
                print(f"  Timing Met: {'YES!' if timing_met(timing) else 'No'}")

    bitstream = main_work / f"{board_name}_frost.bit"
    if bitstream_generated:
        print(f"\nBitstream: {bitstream}")


if __name__ == "__main__":
    main()
