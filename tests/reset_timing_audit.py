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

"""Per-flow reset timing policy manifest and mocked constraint audit.

Audits the active NIC MAC reset constraints across ASIC SDC, OOC reset Tcl,
X3 XDC, and VCU118 XDC without altering active design constraints. Untimed
flows are reported explicitly as untimed and cannot be certified without an
approved max-delay or independently justified reset-width and clock-relation
argument plus post-implementation physical review.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any, Literal

FlowName = Literal["asic", "ooc_h7", "x3", "vcu118"]


@dataclass(frozen=True)
class ExpectedPathFamily:
    """One expected NIC reset timing path family in a flow manifest."""

    family_id: str
    branch: Literal["tx_req_branch", "tx_core_branch", "rx_reset"]
    launch_clock: str
    capture_clock: str
    endpoint_count: int
    policy: Literal[
        "max_delay_datapath_only",
        "max_delay_with_hold_removal",
        "false_path_cut",
        "connectivity_only",
    ]
    max_delay_ns: float | None = None


@dataclass(frozen=True)
class FlowPolicyManifest:
    """Static per-flow expectation for NIC TX/RX reset constraints."""

    flow: FlowName
    constraint_files: tuple[str, ...]
    tx_policy_status: Literal["timed_bounded", "intentionally_untimed_unqualified"]
    requires_physical_review: bool
    families: tuple[ExpectedPathFamily, ...]
    notes: str


@dataclass(frozen=True)
class TxResetSignoff:
    """Explicit engineering signoff required before certifying a TX reset flow."""

    flow: FlowName
    basis: Literal["max_delay", "reset_width_and_clock_relation"]
    justification: str
    physical_review_complete: bool = False


@dataclass(frozen=True)
class ObservedException:
    """One constraint exception recorded by the mocked Tcl evaluator."""

    kind: Literal["max_delay", "false_path"]
    datapath_only: bool
    delay_ns: float | None
    from_items: tuple[str, ...]
    to_items: tuple[str, ...]


@dataclass(frozen=True)
class FlowAuditResult:
    """Structured result of evaluating one flow's active constraints."""

    flow: FlowName
    mode: str
    distinct_sources: tuple[str, ...]
    distinct_endpoints: tuple[str, ...]
    exceptions: tuple[ObservedException, ...]
    timed_tx_endpoints: tuple[str, ...]
    cut_tx_endpoints: tuple[str, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


FLOW_MANIFESTS: dict[FlowName, FlowPolicyManifest] = {
    "asic": FlowPolicyManifest(
        flow="asic",
        constraint_files=("asic/constraint.sdc",),
        tx_policy_status="intentionally_untimed_unqualified",
        requires_physical_review=True,
        families=(
            ExpectedPathFamily(
                family_id="asic_tx_sync_req_pre",
                branch="tx_req_branch",
                launch_clock="core_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=2,
                policy="false_path_cut",
            ),
            ExpectedPathFamily(
                family_id="asic_tx_sync_core_pre",
                branch="tx_core_branch",
                launch_clock="core_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=2,
                policy="false_path_cut",
            ),
            ExpectedPathFamily(
                family_id="asic_rx_sync_pre",
                branch="rx_reset",
                launch_clock="core_clk",
                capture_clock="nic_rx_clk",
                endpoint_count=4,
                policy="false_path_cut",
            ),
        ),
        notes=(
            "asic/constraint.sdc installs set_false_path -to on all 8 MAC async "
            "reset pins (TX and RX, sync_core and sync_req, 2 stages each), "
            "leaving no TX assertion bound."
        ),
    ),
    "ooc_h7": FlowPolicyManifest(
        flow="ooc_h7",
        constraint_files=("fpga/ooc/reset.tcl", "fpga/ooc/levels.tcl"),
        tx_policy_status="intentionally_untimed_unqualified",
        requires_physical_review=True,
        families=(
            ExpectedPathFamily(
                family_id="ooc_tx_sync_req_pre",
                branch="tx_req_branch",
                launch_clock="sys",
                capture_clock="tx",
                endpoint_count=2,
                policy="false_path_cut",
            ),
            ExpectedPathFamily(
                family_id="ooc_tx_sync_core_pre",
                branch="tx_core_branch",
                launch_clock="sys",
                capture_clock="tx",
                endpoint_count=2,
                policy="false_path_cut",
            ),
            ExpectedPathFamily(
                family_id="ooc_rx_sync_pre",
                branch="rx_reset",
                launch_clock="sys",
                capture_clock="rx",
                endpoint_count=4,
                policy="false_path_cut",
            ),
        ),
        notes=(
            "fpga/ooc/reset.tcl checks connectivity and 8 presets per MAC when "
            "inactive (install=0) and cuts all 8 with set_false_path when "
            "installed (install=1); neither establishes TX transport delay."
        ),
    ),
    "x3": FlowPolicyManifest(
        flow="x3",
        constraint_files=("boards/x3/constr/x3.xdc",),
        tx_policy_status="timed_bounded",
        requires_physical_review=True,
        families=(
            ExpectedPathFamily(
                family_id="x3_core_to_tx_sync_req_pre",
                branch="tx_req_branch",
                launch_clock="nic_core_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=2,
                policy="max_delay_datapath_only",
                max_delay_ns=3.0,
            ),
            ExpectedPathFamily(
                family_id="x3_tx_sync_req_to_sample",
                branch="tx_req_branch",
                launch_clock="nic_tx_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=1,
                policy="max_delay_with_hold_removal",
                max_delay_ns=1.0,
            ),
            ExpectedPathFamily(
                family_id="x3_core_to_tx_sync_core_pre",
                branch="tx_core_branch",
                launch_clock="nic_core_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=2,
                policy="max_delay_datapath_only",
                max_delay_ns=3.0,
            ),
            ExpectedPathFamily(
                family_id="x3_tx_sync_core_to_hold_pre",
                branch="tx_core_branch",
                launch_clock="nic_tx_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=3,
                policy="max_delay_with_hold_removal",
                max_delay_ns=1.0,
            ),
            ExpectedPathFamily(
                family_id="x3_tx_core_hold_to_sample",
                branch="tx_core_branch",
                launch_clock="nic_tx_clk",
                capture_clock="nic_tx_clk",
                endpoint_count=1,
                policy="max_delay_with_hold_removal",
                max_delay_ns=1.0,
            ),
            ExpectedPathFamily(
                family_id="x3_rx_sync_pre",
                branch="rx_reset",
                launch_clock="nic_core_clk",
                capture_clock="nic_rx_clk",
                endpoint_count=4,
                policy="false_path_cut",
            ),
        ),
        notes=(
            "boards/x3/constr/x3.xdc bounds the two TX reset branches "
            "independently (req branch: 3.0 ns + 1.0 ns; core branch: "
            "3.0 ns + 1.0 ns + 1.0 ns) while keeping hold/removal on TX-clock "
            "segments and cutting only RX presets."
        ),
    ),
    "vcu118": FlowPolicyManifest(
        flow="vcu118",
        constraint_files=(
            "boards/vcu118/constr/vcu118.xdc",
            "boards/vcu118/constr/vcu118_cdc.tcl",
            "boards/vcu118/vcu118_eth1g.sv",
        ),
        tx_policy_status="timed_bounded",
        requires_physical_review=True,
        families=(
            ExpectedPathFamily(
                family_id="vcu118_core_to_tx_sync_req_pre",
                branch="tx_req_branch",
                launch_clock="core_clk",
                capture_clock="tx_or_pcs_clk",
                endpoint_count=4,
                policy="max_delay_datapath_only",
                max_delay_ns=3.0,
            ),
            ExpectedPathFamily(
                family_id="vcu118_tx_sync_req_to_sample",
                branch="tx_req_branch",
                launch_clock="tx_or_pcs_clk",
                capture_clock="tx_or_pcs_clk",
                endpoint_count=2,
                policy="max_delay_with_hold_removal",
                max_delay_ns=1.0,
            ),
            ExpectedPathFamily(
                family_id="vcu118_core_to_tx_sync_core_pre",
                branch="tx_core_branch",
                launch_clock="core_clk",
                capture_clock="tx_or_pcs_clk",
                endpoint_count=4,
                policy="max_delay_datapath_only",
                max_delay_ns=3.0,
            ),
            ExpectedPathFamily(
                family_id="vcu118_tx_sync_core_to_hold_pre",
                branch="tx_core_branch",
                launch_clock="tx_or_pcs_clk",
                capture_clock="tx_or_pcs_clk",
                endpoint_count=6,
                policy="max_delay_with_hold_removal",
                max_delay_ns=1.0,
            ),
            ExpectedPathFamily(
                family_id="vcu118_tx_core_hold_to_sample",
                branch="tx_core_branch",
                launch_clock="tx_or_pcs_clk",
                capture_clock="tx_or_pcs_clk",
                endpoint_count=2,
                policy="max_delay_with_hold_removal",
                max_delay_ns=1.0,
            ),
            ExpectedPathFamily(
                family_id="vcu118_rx_sync_pre",
                branch="rx_reset",
                launch_clock="core_clk",
                capture_clock="rx_or_pcs_clk",
                endpoint_count=8,
                policy="false_path_cut",
            ),
        ),
        notes=(
            "boards/vcu118/constr/vcu118.xdc bounds both 10G (nic_mac) and 1G "
            "(nic_1g_mac) TX reset branches independently and cuts only RX "
            "presets. VCU118 1G clk_ok_q is registered on i_clk_div4 in "
            "vcu118_eth1g.sv; legacy -from $pcs_clk XDC selectors remain "
            "pending endpoint-verified narrowing."
        ),
    ),
}


def _run_tcl(script_text: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    with tempfile.NamedTemporaryFile("w", suffix=".tcl", delete=False) as handle:
        handle.write(script_text)
        script_path = Path(handle.name)
    try:
        return subprocess.run(
            ["tclsh", str(script_path)],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    finally:
        script_path.unlink(missing_ok=True)


def _parse_exception_lines(stdout: str) -> list[ObservedException]:
    exceptions: list[ObservedException] = []
    for line in stdout.splitlines():
        if line.startswith("MAX_DELAY|"):
            _, dp, delay_s, from_s, to_s = line.split("|", 4)
            exceptions.append(
                ObservedException(
                    kind="max_delay",
                    datapath_only=(dp == "1"),
                    delay_ns=float(delay_s),
                    from_items=tuple(t for t in from_s.split() if t),
                    to_items=tuple(t for t in to_s.split() if t),
                )
            )
        elif line.startswith("FALSE_PATH|"):
            _, from_s, to_s = line.split("|", 2)
            exceptions.append(
                ObservedException(
                    kind="false_path",
                    datapath_only=False,
                    delay_ns=None,
                    from_items=tuple(t for t in from_s.split() if t),
                    to_items=tuple(t for t in to_s.split() if t),
                )
            )
    return exceptions


def audit_asic_sdc(
    repo_root: Path,
    *,
    sdc_text: str | None = None,
    extra_async_pins: tuple[str, ...] = (),
    omit_async_pins: tuple[str, ...] = (),
) -> FlowAuditResult:
    """Evaluate asic/constraint.sdc reset false-path loop against a mocked netlist."""
    raw = (
        sdc_text
        if sdc_text is not None
        else (repo_root / "asic" / "constraint.sdc").read_text(encoding="utf-8")
    )
    start_marker = "set reset_chains {}"
    idx = raw.find(start_marker)
    if idx < 0:
        return FlowAuditResult(
            flow="asic",
            mode="parse_error",
            distinct_sources=(),
            distinct_endpoints=(),
            exceptions=(),
            timed_tx_endpoints=(),
            cut_tx_endpoints=(),
            errors=("missing reset_chains block in asic/constraint.sdc",),
            warnings=(),
        )
    reset_block = raw[idx:]
    mac_prefix = "soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc"
    default_pins = [
        f"{mac_prefix}.{domain}.{chain}.stage{stage}/SET"
        for domain in ("u_tx_reset", "u_rx_reset")
        for chain in ("sync_core", "sync_req")
        for stage in (0, 1)
    ] + [
        "soc.gen_soc_power_on.preset.stage0/SET",
        "soc.gen_soc_power_on.preset.stage1/SET",
        "soc.unrelated_ff/RN",
    ]
    pins = [p for p in default_pins if p not in set(omit_async_pins)]
    pins.extend(extra_async_pins)
    pin_list_tcl = " ".join(f"{{{p}}}" for p in pins)
    harness = (
        "set cpu_boundary 0\n"
        f"set ::mock_async_pins [list {pin_list_tcl}]\n"
        "proc all_registers {args} { return $::mock_async_pins }\n"
        "proc get_full_name {pin} { return $pin }\n"
        "proc set_false_path {args} {\n"
        '    set to_idx [lsearch -exact $args "-to"]\n'
        '    set from_idx [lsearch -exact $args "-from"]\n'
        '    set from_v [expr {$from_idx >= 0 ? [lindex $args [expr {$from_idx + 1}]] : ""}]\n'
        '    set to_v [expr {$to_idx >= 0 ? [lindex $args [expr {$to_idx + 1}]] : ""}]\n'
        '    puts "FALSE_PATH|[join $from_v { }]|[join $to_v { }]"\n'
        "}\n"
        "proc set_max_delay {args} {\n"
        '    set dp [expr {[lsearch -exact $args "-datapath_only"] >= 0 ? 1 : 0}]\n'
        '    set from_idx [lsearch -exact $args "-from"]\n'
        '    set to_idx [lsearch -exact $args "-to"]\n'
        '    set delay ""\n'
        "    foreach tok $args {\n"
        "        if {[string is double -strict $tok]} { set delay $tok; break }\n"
        "    }\n"
        '    set from_v [expr {$from_idx >= 0 ? [lindex $args [expr {$from_idx + 1}]] : ""}]\n'
        '    set to_v [expr {$to_idx >= 0 ? [lindex $args [expr {$to_idx + 1}]] : ""}]\n'
        '    puts "MAX_DELAY|$dp|$delay|[join $from_v { }]|[join $to_v { }]"\n'
        "}\n"
        f"{reset_block}\n"
    )
    proc = _run_tcl(harness, repo_root)
    errors: list[str] = []
    warnings: list[str] = []
    if proc.returncode != 0:
        errors.append(proc.stderr.strip() or f"tclsh exited with {proc.returncode}")
    exceptions = _parse_exception_lines(proc.stdout)
    mac_cut_pins: list[str] = []
    tx_cut: list[str] = []
    seen_cut: set[str] = set()
    for exc in exceptions:
        if exc.kind == "false_path":
            for pin in exc.to_items:
                if pin.startswith(mac_prefix):
                    if pin in seen_cut:
                        errors.append(f"duplicate false_path target {pin}")
                    seen_cut.add(pin)
                    mac_cut_pins.append(pin)
                    if ".u_tx_reset." in pin:
                        tx_cut.append(pin)
    if not errors and len(mac_cut_pins) != 8:
        errors.append(
            f"expected 8 MAC async reset cuts in ASIC SDC, got {len(mac_cut_pins)}"
        )
    if tx_cut:
        warnings.append(
            "ASIC SDC cuts all 4 TX MAC async reset pins with set_false_path; "
            "TX assertion delay is untimed and unqualified"
        )
    return FlowAuditResult(
        flow="asic",
        mode="installed_false_path_cut",
        distinct_sources=("core_clk",),
        distinct_endpoints=tuple(sorted(seen_cut)),
        exceptions=tuple(exceptions),
        timed_tx_endpoints=(),
        cut_tx_endpoints=tuple(sorted(tx_cut)),
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def audit_ooc_reset_tcl(
    repo_root: Path,
    *,
    install: bool,
    dual: bool = False,
    extra_presets: tuple[str, ...] = (),
    omit_presets: tuple[str, ...] = (),
    extra_tcl: str = "",
) -> FlowAuditResult:
    """Evaluate fpga/ooc/reset.tcl in inactive (install=0) or installed (install=1) mode."""
    ooc_dir = repo_root / "fpga" / "ooc"
    macs = [("platform/soc/nic_mac/u_cdc", "tx", "rx")]
    if dual:
        macs.append(("platform/soc/nic_1g_mac/u_cdc", "pcs", "pcs"))
    setup_lines: list[str] = [
        f"set here {{{ooc_dir}}}",
        "foreach lib {queries boundary gray levels reset} {source $here/$lib.tcl}",
        f"set oq::install {1 if install else 0}",
        "set oq::soc platform/soc",
        "proc oq::rootOf {tag} {",
        '    if {$tag eq "C10"} {return platform/soc/nic_mac/u_cdc}',
        '    if {$tag eq "C1"} {return platform/soc/nic_1g_mac/u_cdc}',
        '    error "unknown root $tag"',
        "}",
        "proc oq::timed {id src dst a b limit} {}",
        "proc cell {name type {clock {}}} {",
        "    set ::type($name) $type",
        "    set ::clock($name) $clock",
        "    set ::async($name) [expr {$clock ne {}}]",
        "}",
        "proc wire {from to} {set ::driver($to) $from}",
        "proc option {words key} {",
        "    set i [lsearch -exact $words $key]",
        "    return [expr {$i < 0 ? {} : [lindex $words [expr {$i+1}]]}]",
        "}",
        "proc get_cells {args} {",
        "    set pins [option $args -of_objects]",
        "    if {[llength $pins]} {return [lmap pin $pins {file dirname $pin}]}",
        "    return [lsearch -all -inline -regexp [array names ::type] [option $args -regexp]]",
        "}",
        "proc get_nets {args} {",
        "    return [lmap pin [option $args -of_objects] {",
        "        expr {[info exists ::driver($pin)] ? $::driver($pin) : $pin}",
        "    }]",
        "}",
        "proc get_pins {args} {",
        "    set filter [option $args -filter]",
        "    set from [option $args -of_objects]",
        "    set rx [option $args -regexp]",
        '    if {$rx ne ""} {',
        "        set out {}",
        "        foreach c [array names ::type] {",
        "            foreach p {PRE D Q C} {",
        '                set full "$c/$p"',
        "                if {[regexp -- $rx $full] && $full ni $::omitted_pins} {lappend out $full}",
        "            }",
        "        }",
        "        foreach p $::extra_pins {",
        "            if {[regexp -- $rx $p]} {lappend out $p}",
        "        }",
        "        return $out",
        "    }",
        "    switch $filter {",
        "        {DIRECTION == OUT} {return $from}",
        "        {DIRECTION == IN} {",
        "            return [lmap pin [array names ::driver] {",
        "                if {$::driver($pin) ni $from} {continue}",
        "                set pin",
        "            }]",
        "        }",
        "    }",
        "    return [lmap cell $from {string cat $cell / [lindex $filter end]}]",
        "}",
        "proc get_clocks {args} {",
        "    set pin [option $args -of_objects]",
        "    return [list $::clock([file dirname $pin])]",
        "}",
        "proc get_property {prop obj} {",
        "    switch $prop {",
        "        NAME {return $obj}",
        "        REF_NAME {return $::type($obj)}",
        "        ASYNC_REG {return $::async($obj)}",
        "        REF_PIN_NAME {return [file tail $obj]}",
        "        PERIOD {return 3.0}",
        "        IS_SEQUENTIAL {return [expr {$::clock($obj) ne {}}]}",
        "        default {return 0}",
        "    }",
        "}",
        "proc set_false_path {args} {",
        '    set to_idx [lsearch -exact $args "-to"]',
        '    set to_v [expr {$to_idx >= 0 ? [lindex $args [expr {$to_idx + 1}]] : ""}]',
        '    puts "FALSE_PATH||[join $to_v { }]"',
        "}",
        "proc set_max_delay {args} {",
        '    set dp [expr {[lsearch -exact $args "-datapath_only"] >= 0 ? 1 : 0}]',
        '    set from_idx [lsearch -exact $args "-from"]',
        '    set to_idx [lsearch -exact $args "-to"]',
        '    set delay ""',
        "    foreach tok $args {",
        "        if {[string is double -strict $tok]} { set delay $tok; break }",
        "    }",
        '    set from_v [expr {$from_idx >= 0 ? [lindex $args [expr {$from_idx + 1}]] : ""}]',
        '    set to_v [expr {$to_idx >= 0 ? [lindex $args [expr {$to_idx + 1}]] : ""}]',
        '    puts "MAX_DELAY|$dp|$delay|[join $from_v { }]|[join $to_v { }]"',
        "}",
        "cell gnd_cell GND",
        f"set ::omitted_pins [list {' '.join('{' + p + '}' for p in omit_presets)}]",
        f"set ::extra_pins [list {' '.join('{' + p + '}' for p in extra_presets)}]",
    ]
    sources: list[str] = []
    expected_presets: list[str] = []
    for root, tx_clk, rx_clk in macs:
        for port, idx, clk in (("tx", 0, tx_clk), ("rx", 1, rx_clk)):
            src_core = f"{root}/rst_for_{port}_q_reg"
            src_req = f"{root}/u_mac_reset/gen_domain[{idx}].req_q_reg"
            sources.extend((src_core, src_req))
            setup_lines.append(f"cell {{{src_core}}} FDRE sys")
            setup_lines.append(f"cell {{{src_req}}} FDRE sys")
            for sync, src in (("sync_core", src_core), ("sync_req", src_req)):
                base = f"{root}/u_{port}_reset/{sync}/chain_q_reg"
                for stage in (0, 1):
                    reg = f"{base}[{stage}]"
                    pre = f"{reg}/PRE"
                    expected_presets.append(pre)
                    setup_lines.append(f"cell {{{reg}}} FDPE {clk}")
                    setup_lines.append(f"wire {{{src}/Q}} {{{pre}}}")
                    if stage == 0:
                        setup_lines.append(f"wire {{gnd_cell/G}} {{{reg}/D}}")
                    else:
                        setup_lines.append(f"wire {{{base}[0]/Q}} {{{reg}/D}}")
    setup_lines.append(
        f"oq::resetChains [dict create split 0 dual {1 if dual else 0} por 0 has_reset_hold 0]"
    )
    if extra_tcl:
        setup_lines.append(extra_tcl)
    proc = _run_tcl("\n".join(setup_lines) + "\n", repo_root)
    errors: list[str] = []
    warnings: list[str] = []
    if proc.returncode != 0:
        errors.append(proc.stderr.strip() or f"tclsh exited with {proc.returncode}")
    exceptions = _parse_exception_lines(proc.stdout)
    tx_cut: list[str] = []
    tx_timed: list[str] = []
    seen_cut: set[str] = set()
    for exc in exceptions:
        if exc.kind == "false_path":
            for pin in exc.to_items:
                if pin in seen_cut:
                    errors.append(f"duplicate false_path target {pin}")
                seen_cut.add(pin)
                if "/u_tx_reset/" in pin:
                    tx_cut.append(pin)
        elif exc.kind == "max_delay":
            for pin in exc.to_items:
                if "/u_tx_reset/" in pin:
                    tx_timed.append(pin)
    overlap = sorted(set(tx_cut) & set(tx_timed))
    if overlap:
        errors.append(
            f"false_path overrides bounded TX reset pin(s): {', '.join(overlap)}"
        )
    mode = "installed_false_path_cut" if install else "inactive_connectivity_only"
    if install:
        if not errors and len(seen_cut) != 8 * (2 if dual else 1):
            errors.append(
                f"expected {8 * (2 if dual else 1)} installed MAC false paths, got {len(seen_cut)}"
            )
        warnings.append(
            "fpga/ooc/reset.tcl installed mode cuts all MAC presets including TX; "
            "TX transport delay is untimed"
        )
    else:
        if exceptions:
            errors.append("inactive ooc reset audit must not install timing exceptions")
        warnings.append(
            "fpga/ooc/reset.tcl inactive mode checks connectivity only and does not "
            "establish TX transport delay"
        )
    return FlowAuditResult(
        flow="ooc_h7",
        mode=mode,
        distinct_sources=tuple(sorted(sources)),
        distinct_endpoints=tuple(sorted(expected_presets)),
        exceptions=tuple(exceptions),
        timed_tx_endpoints=tuple(sorted(set(tx_timed) - set(tx_cut))),
        cut_tx_endpoints=tuple(sorted(tx_cut)),
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def _extract_xdc_reset_statements(xdc_text: str) -> str:
    """Extract active NIC TX/RX reset set_max_delay and set_false_path statements."""
    # Join backslash-continued or bracket-continued Tcl commands cleanly.
    commands: list[str] = []
    current: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    for line in xdc_text.splitlines():
        stripped = line.strip()
        if not current and (not stripped or stripped.startswith("#")):
            continue
        current.append(line)
        # Update structural nesting ignoring escaped chars.
        escaped = False
        for ch in line:
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth = max(0, brace_depth - 1)
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
        if brace_depth == 0 and bracket_depth == 0 and not line.rstrip().endswith("\\"):
            cmd = "\n".join(current)
            named_reset = "u_tx_reset" in cmd or "u_rx_reset" in cmd
            reset_pin = re.search(r"/PRE\b", cmd) is not None or any(
                name in cmd
                for name in (
                    "chain_q_reg",
                    "core_hold_q_reg",
                    "req_sample_q_reg",
                    "core_sample_q_reg",
                )
            )
            if ("set_max_delay" in cmd and named_reset) or (
                "set_false_path" in cmd and (named_reset or reset_pin)
            ):
                commands.append(cmd)
            current = []
    return "\n".join(commands)


def audit_fpga_xdc_tx_reset(
    repo_root: Path,
    flow: Literal["x3", "vcu118"],
    *,
    xdc_text: str | None = None,
    extra_pins: tuple[str, ...] = (),
    omit_pins: tuple[str, ...] = (),
    extra_tcl: str = "",
) -> FlowAuditResult:
    """Evaluate active X3 or VCU118 TX/RX reset XDC rules against a mocked netlist."""
    xdc_rel = (
        Path("boards/x3/constr/x3.xdc")
        if flow == "x3"
        else Path("boards/vcu118/constr/vcu118.xdc")
    )
    raw = (
        xdc_text
        if xdc_text is not None
        else (repo_root / xdc_rel).read_text(encoding="utf-8")
    )
    extracted = _extract_xdc_reset_statements(raw)
    if not extracted.strip():
        return FlowAuditResult(
            flow=flow,
            mode="parse_error",
            distinct_sources=(),
            distinct_endpoints=(),
            exceptions=(),
            timed_tx_endpoints=(),
            cut_tx_endpoints=(),
            errors=(f"no TX/RX reset constraints extracted from {xdc_rel}",),
            warnings=(),
        )
    mac_names = ("nic_mac",) if flow == "x3" else ("nic_mac", "nic_1g_mac")
    base_prefix = "u_frost_subsystem/soc"
    pins: list[str] = []
    cells: list[str] = []
    expected_tx_req_pre: set[str] = set()
    expected_tx_core_pre: set[str] = set()
    expected_req_sample: set[str] = set()
    expected_core_hold: set[str] = set()
    expected_core_sample: set[str] = set()
    expected_rx_pre: set[str] = set()
    for mac in mac_names:
        cdc = f"{base_prefix}/{mac}/u_cdc"
        for stage in (0, 1):
            p_req = f"{cdc}/u_tx_reset/sync_req/chain_q_reg[{stage}]/PRE"
            p_core = f"{cdc}/u_tx_reset/sync_core/chain_q_reg[{stage}]/PRE"
            pins.extend((p_req, p_core))
            expected_tx_req_pre.add(p_req)
            expected_tx_core_pre.add(p_core)
            for rx_chain in ("sync_core", "sync_req"):
                p_rx = f"{cdc}/u_rx_reset/{rx_chain}/chain_q_reg[{stage}]/PRE"
                pins.append(p_rx)
                expected_rx_pre.add(p_rx)
        cells.append(f"{cdc}/u_tx_reset/sync_req/chain_q_reg[1]")
        cells.append(f"{cdc}/u_tx_reset/sync_core/chain_q_reg[1]")
        cells.append(f"{cdc}/u_tx_reset/core_hold_q_reg[2]")
        p_rsamp = f"{cdc}/u_tx_reset/req_sample_q_reg[0]/D"
        p_csamp = f"{cdc}/u_tx_reset/core_sample_q_reg[0]/D"
        pins.extend((p_rsamp, p_csamp))
        expected_req_sample.add(p_rsamp)
        expected_core_sample.add(p_csamp)
        for hold_idx in (0, 1, 2):
            p_hold = f"{cdc}/u_tx_reset/core_hold_q_reg[{hold_idx}]/PRE"
            pins.append(p_hold)
            expected_core_hold.add(p_hold)
    if flow == "x3":
        pins.append("cpu_clock_source/u_rst/chain_q_reg[0]/PRE")
        pins.append("cpu_clock_source/u_rst/chain_q_reg[1]/PRE")
    pins = [p for p in pins if p not in set(omit_pins)]
    pins.extend(extra_pins)
    pin_tcl = " ".join(f"{{{p}}}" for p in pins)
    cell_tcl = " ".join(f"{{{c}}}" for c in cells)
    core_var = "nic_core_clk" if flow == "x3" else "core_clk"
    harness = (
        f"set {core_var} [list clk_core]\n"
        "set nic_rx_clk [list clk_rx]\n"
        "set nic_tx_clk [list clk_tx]\n"
        f"set ::all_pins [list {pin_tcl}]\n"
        f"set ::all_cells [list {cell_tcl}]\n"
        "proc _match_vivado_glob {pat item} {\n"
        "    set rx [string map {. \\\\. [ \\\\[ ] \\\\] ( \\\\( ) \\\\) + \\\\+ ^ \\\\^ $ \\\\$ * .* ? .} $pat]\n"
        '    return [regexp -- "^${rx}$" $item]\n'
        "}\n"
        "proc _eval_filter {items expr_str} {\n"
        "    set out {}\n"
        "    foreach item $items {\n"
        "        set e $expr_str\n"
        '        set e [regsub -all {NAME\\s*=~\\s*"([^"]+)"} $e {[_match_vivado_glob {\\1} $item]}]\n'
        "        if {[expr $e]} { lappend out $item }\n"
        "    }\n"
        "    return $out\n"
        "}\n"
        "proc get_pins {args} {\n"
        '    set idx [lsearch -exact $args "-filter"]\n'
        "    if {$idx >= 0} { return [_eval_filter $::all_pins [lindex $args [expr {$idx + 1}]]] }\n"
        "    return $::all_pins\n"
        "}\n"
        "proc get_cells {args} {\n"
        '    set idx [lsearch -exact $args "-filter"]\n'
        "    if {$idx >= 0} { return [_eval_filter $::all_cells [lindex $args [expr {$idx + 1}]]] }\n"
        "    return $::all_cells\n"
        "}\n"
        "proc set_max_delay {args} {\n"
        '    set dp [expr {[lsearch -exact $args "-datapath_only"] >= 0 ? 1 : 0}]\n'
        '    set from_idx [lsearch -exact $args "-from"]\n'
        '    set to_idx [lsearch -exact $args "-to"]\n'
        '    set delay ""\n'
        "    foreach tok $args {\n"
        "        if {[string is double -strict $tok]} { set delay $tok; break }\n"
        "    }\n"
        '    set from_v [expr {$from_idx >= 0 ? [lindex $args [expr {$from_idx + 1}]] : ""}]\n'
        '    set to_v [expr {$to_idx >= 0 ? [lindex $args [expr {$to_idx + 1}]] : ""}]\n'
        '    puts "MAX_DELAY|$dp|$delay|[join $from_v { }]|[join $to_v { }]"\n'
        "}\n"
        "proc set_false_path {args} {\n"
        '    set from_idx [lsearch -exact $args "-from"]\n'
        '    set to_idx [lsearch -exact $args "-to"]\n'
        '    set from_v [expr {$from_idx >= 0 ? [lindex $args [expr {$from_idx + 1}]] : ""}]\n'
        '    set to_v [expr {$to_idx >= 0 ? [lindex $args [expr {$to_idx + 1}]] : ""}]\n'
        '    puts "FALSE_PATH|[join $from_v { }]|[join $to_v { }]"\n'
        "}\n"
        f"{extracted}\n"
        f"{extra_tcl}\n"
    )
    proc = _run_tcl(harness, repo_root)
    errors: list[str] = []
    if proc.returncode != 0:
        errors.append(proc.stderr.strip() or f"tclsh exited with {proc.returncode}")
    exceptions = _parse_exception_lines(proc.stdout)

    all_expected_tx = (
        expected_tx_req_pre
        | expected_tx_core_pre
        | expected_req_sample
        | expected_core_hold
        | expected_core_sample
    )
    seen_max_delay_targets: dict[str, ObservedException] = {}
    false_path_targets: set[str] = set()
    distinct_sources: set[str] = set()
    distinct_endpoints: set[str] = set()

    for exc in exceptions:
        distinct_sources.update(exc.from_items)
        distinct_endpoints.update(exc.to_items)
        if exc.kind == "max_delay":
            if not exc.to_items:
                errors.append("set_max_delay matched zero endpoints")
            if len(exc.to_items) != len(set(exc.to_items)):
                errors.append(
                    "duplicate endpoint matched within a single set_max_delay"
                )
            for ep in exc.to_items:
                if ep in seen_max_delay_targets:
                    errors.append(f"duplicate set_max_delay targeting {ep}")
                seen_max_delay_targets[ep] = exc
                if ep not in all_expected_tx:
                    errors.append(f"out-of-domain set_max_delay endpoint {ep}")
        elif exc.kind == "false_path":
            for ep in exc.to_items:
                if ep in false_path_targets:
                    errors.append(f"duplicate set_false_path targeting {ep}")
                false_path_targets.add(ep)

    # Check overlapping false_path shadowing any bounded TX reset endpoint.
    tx_cut = sorted(false_path_targets & all_expected_tx)
    if tx_cut:
        errors.append(
            "overlapping set_false_path shadows bounded TX reset endpoint(s): "
            + ", ".join(tx_cut)
        )

    # Validate each independent TX reset branch family (never summed as one serial chain).
    def _check_family(
        label: str,
        expected_eps: set[str],
        *,
        expected_delay: float,
        expected_datapath_only: bool,
        expected_from_check: Any,
    ) -> None:
        missing = sorted(expected_eps - set(seen_max_delay_targets))
        if missing:
            errors.append(f"missing {label} constraint for: {', '.join(missing)}")
            return
        for ep in sorted(expected_eps):
            exc = seen_max_delay_targets[ep]
            if exc.delay_ns != expected_delay:
                errors.append(
                    f"{label} endpoint {ep} has delay {exc.delay_ns} ns, expected {expected_delay} ns"
                )
            if exc.datapath_only is not expected_datapath_only:
                errors.append(
                    f"{label} endpoint {ep} datapath_only={exc.datapath_only}, "
                    f"expected {expected_datapath_only}"
                )
            if not expected_from_check(exc.from_items):
                errors.append(
                    f"{label} endpoint {ep} has out-of-domain launch {exc.from_items}"
                )

    _check_family(
        "tx_req_branch_presets",
        expected_tx_req_pre,
        expected_delay=3.0,
        expected_datapath_only=True,
        expected_from_check=lambda src: src == ("clk_core",),
    )
    _check_family(
        "tx_core_branch_presets",
        expected_tx_core_pre,
        expected_delay=3.0,
        expected_datapath_only=True,
        expected_from_check=lambda src: src == ("clk_core",),
    )
    _check_family(
        "tx_req_branch_sample",
        expected_req_sample,
        expected_delay=1.0,
        expected_datapath_only=False,
        expected_from_check=lambda src: (
            bool(src)
            and all(s.endswith("/u_tx_reset/sync_req/chain_q_reg[1]") for s in src)
        ),
    )
    _check_family(
        "tx_core_branch_hold",
        expected_core_hold,
        expected_delay=1.0,
        expected_datapath_only=False,
        expected_from_check=lambda src: (
            bool(src)
            and all(s.endswith("/u_tx_reset/sync_core/chain_q_reg[1]") for s in src)
        ),
    )
    _check_family(
        "tx_core_branch_sample",
        expected_core_sample,
        expected_delay=1.0,
        expected_datapath_only=False,
        expected_from_check=lambda src: (
            bool(src) and all(s.endswith("/u_tx_reset/core_hold_q_reg[2]") for s in src)
        ),
    )

    missing_rx_cut = sorted(expected_rx_pre - false_path_targets)
    if missing_rx_cut:
        errors.append(f"missing RX reset false_path for: {', '.join(missing_rx_cut)}")

    timed_tx = sorted(
        set(seen_max_delay_targets) & all_expected_tx - false_path_targets
    )
    return FlowAuditResult(
        flow=flow,
        mode="active_xdc_timed_tx",
        distinct_sources=tuple(sorted(distinct_sources)),
        distinct_endpoints=tuple(sorted(distinct_endpoints)),
        exceptions=tuple(exceptions),
        timed_tx_endpoints=tuple(timed_tx),
        cut_tx_endpoints=tuple(tx_cut),
        errors=tuple(errors),
        warnings=(),
    )


def audit_vcu118_1g_clk_ok_attribution(repo_root: Path) -> dict[str, Any]:
    """Inventory the VCU118 1G clk_ok_q launch clock across RTL, XDC, CDC Tcl, and OOC."""
    eth1g = (repo_root / "boards/vcu118/vcu118_eth1g.sv").read_text(encoding="utf-8")
    xdc = (repo_root / "boards/vcu118/constr/vcu118.xdc").read_text(encoding="utf-8")
    cdc_tcl = (repo_root / "boards/vcu118/constr/vcu118_cdc.tcl").read_text(
        encoding="utf-8"
    )
    levels_tcl = (repo_root / "fpga/ooc/levels.tcl").read_text(encoding="utf-8")
    h7_tpl = (repo_root / "fpga/ooc/templates/h7_bus.sv.in").read_text(encoding="utf-8")

    rtl_clk_ok_on_div4 = bool(
        re.search(
            r"always_ff\s*@\(posedge\s+i_clk_div4\)\s*clk_ok_q\s*<=", eth1g, re.DOTALL
        )
    )
    rtl_drives_clk_ok_and_reset_done = (
        "assign o_tx_clk_ok    = clk_ok_q;" in eth1g
        and "assign o_rx_clk_ok    = clk_ok_q;" in eth1g
        and "o_phy_status[nic_pkg::PhyStatusBitGtResetDone]   = clk_ok_q;" in eth1g
    )
    xdc_has_pcs_selector_on_clk_ok = bool(
        re.search(
            r"set_max_delay -datapath_only 3\.0 -from \$pcs_clk -to \[filter \$gmii_levels \{[^}]*"
            r"u_clk_ok_sync/\*[^}]*u_phy_status_sync/stage_q_reg\[0\]\[1\]/D",
            xdc,
            re.DOTALL,
        )
    )
    cdc_tcl_rejects_pcs_launch = "VCU118 CDC found a PCS launch into" in cdc_tcl
    ooc_levels_uses_pcs_sys = (
        "u_clk_ok_sync 2 pcs sys" in levels_tcl
        and "foreach bit {1 4} {level $phy $bit 1 pcs sys 3.0}" in levels_tcl
    )
    h7_models_clk_ok_in_pcs_bank = "i_nic_1g_clk_ok_q <= i_nic_1g_clk_ok;" in h7_tpl

    return {
        "rtl_clk_ok_on_div4": rtl_clk_ok_on_div4,
        "rtl_drives_clk_ok_and_reset_done": rtl_drives_clk_ok_and_reset_done,
        "xdc_has_pcs_selector_on_clk_ok": xdc_has_pcs_selector_on_clk_ok,
        "cdc_tcl_rejects_pcs_launch": cdc_tcl_rejects_pcs_launch,
        "ooc_levels_uses_pcs_sys": ooc_levels_uses_pcs_sys,
        "h7_models_clk_ok_in_pcs_bank": h7_models_clk_ok_in_pcs_bank,
        "status": "selector_and_ooc_attribution_review_pending",
        "active_constraints_modified": False,
    }


def evaluate_tx_reset_certification(
    audit: FlowAuditResult, signoff: TxResetSignoff | None = None
) -> tuple[bool, tuple[str, ...]]:
    """Gate TX reset crossing certification on timing policy and physical review.

    A text-only or mocked audit cannot close physical timing. Untimed flows
    (ASIC SDC, OOC reset Tcl) also require an explicit signed-off max-delay
    or independently justified reset-width and clock-relationship argument.
    """
    manifest = FLOW_MANIFESTS[audit.flow]
    reasons: list[str] = list(audit.errors)
    if audit.cut_tx_endpoints or manifest.tx_policy_status != "timed_bounded":
        if signoff is None or signoff.flow != audit.flow:
            reasons.append(
                f"{audit.flow} TX reset crossing is untimed; requires a signed-off "
                "max-delay or reset-width/clock-relationship justification"
            )
        elif not signoff.justification.strip():
            reasons.append(f"{audit.flow} signoff requires a non-empty justification")
    if signoff is None or not signoff.physical_review_complete:
        reasons.append(
            f"{audit.flow} requires post-implementation physical review of exception "
            "precedence, actual launch/capture clocks, endpoint cardinalities, "
            "setup, hold, recovery, and removal"
        )
    return (len(reasons) == 0, tuple(reasons))
