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

"""Check shell boundaries, domain-specific clocks, reset and CDC selectors."""

import re
import subprocess
from collections import Counter
from dataclasses import replace

import pytest

from fpga.ooc import manifest as mf
from fpga.ooc.variants import TOPS, Case, Features, matrix


def run_tcl(tmp_path, source):
    """Use a script file so Tcl propagates uncaught errors to the test."""
    path = tmp_path / "test.tcl"
    path.write_text(f"set here {{{mf.HERE}}}\nsource $here/flow.tcl\n" + source)
    return subprocess.run(
        ["tclsh", path], cwd=tmp_path, check=True, text=True, capture_output=True
    ).stdout


@pytest.fixture(scope="module")
def receiver():
    """Load the independent declarations once for the shell matrix."""
    return mf.check_lock(mf.HERE.parents[1], mf.HERE / "interfaces.lock")[:2]


def test_vector_widths(receiver):
    """Both vector shells must pass each matrix width through to the RTL."""
    features, modules = receiver
    cases = [c for c in matrix() if c.h in (5, 6)]
    assert sorted((c.div, c.h, c.width) for c in cases) == [
        (div, h, width) for div in (1, 2) for h in (5, 6) for width in (128, 256, 512)
    ]
    for case in cases:
        text, _, _, defines, params = mf.render(case, features, modules)
        assert params["V_BITS"] == case.width, case
        instance = "cpu_inst" if case.h == 5 else "u_vec_unit"
        connections = mf.connections(mf.preprocess(text, defines), instance)
        assert connections["parameter", "VLEN"] == "V_BITS", case


def test_primary_shells(receiver):
    """All eleven production associations remain in declared order."""
    f, modules = receiver
    ports = overrides = instances = 0
    for h in range(1, 8):
        _, _, ledger, _, _ = mf.render(Case(h), f, modules)
        for inst in ledger.values():
            ports += len(inst["ports"])
            overrides += len(inst["parameters"])
            instances += 1
    assert (ports, instances) == (
        1166
        + 4 * int(f.has_keys)
        + 2 * int(f.has_reply_keys)
        + int(f.has_vector_events)
        + 3 * int(f.has_uncached_pbmt),
        11,
    )
    assert overrides == 209 + int(f.has_keys) + 6 * int(f.has_vector)


def test_reply_key_banks(receiver):
    """Older receivers keep their ports. Each wider address adds eight key bits."""
    f, modules = receiver
    legacy = replace(f, has_reply_keys=False)
    for h, module, port, bank in (
        (3, "frost_hart", "o_coherent_r_key", "o_coherent_r_key"),
        (5, "frost_cluster_memory", "i_coherent_r_key", "i_cm_coherent_r_key"),
        (9, "coherence_l1d", "o_r_key", "o_r_key"),
    ):
        path, header = modules[module]
        stripped, removed = re.subn(
            rf"(?:input|output) logic \[[^,]+\] {port}, ", "", header
        )
        assert removed == int(f.has_reply_keys)
        without = {**modules, module: (path, stripped)}
        for ddr in (30, 31):
            c = Case(h, ddr=ddr)
            _, old, _, _, _ = mf.render(c, legacy, without)
            _, current, _, _, _ = mf.render(c, f, modules)
            assert bank not in old and (bank in current) == f.has_reply_keys
            if f.has_reply_keys:
                bits = 272 if ddr == 31 and f.has_ddr31_alias else 264
                delta = (1, 0, bits, 0) if h == 5 else (0, 1, 0, bits)
                assert mf.expected_counts(c, f) == tuple(
                    a + b
                    for a, b in zip(mf.expected_counts(c, legacy), delta, strict=True)
                )


def test_uncached_attribute_ports(receiver):
    """Render a receiver with and without the uncached attribute ports."""
    f, modules = receiver
    banks = {
        2: ("o_uncached_write_pbmt",),
        5: ("o_uncached_write_pbmt",),
        6: ("o_unc_req_pbmt",),
        9: ("i_lq_mem_read_is_mmio", "o_lq_mem_request_is_mmio"),
    }
    without = dict(modules)
    for module, name, default in (
        ("cpu_ooo", "o_uncached_write_pbmt", ""),
        ("vec_unit", "o_unc_req_pbmt", ""),
        ("data_mem_request_router", "i_lq_mem_read_is_mmio", " = 1'b0"),
        ("data_mem_request_router", "o_lq_mem_request_is_mmio", ""),
    ):
        path, header = without[module]
        direction = "input" if name.startswith("i_") else "output"
        declaration = f"{direction} logic {name}{default}, "
        assert header.count(declaration) == int(f.has_uncached_pbmt)
        without[module] = (path, header.replace(declaration, ""))
    for h, names in banks.items():
        shells = {}
        for present, headers in ((f.has_uncached_pbmt, modules), (False, without)):
            caps = replace(f, has_uncached_pbmt=present)
            _, samples, _, _, _ = mf.render(Case(h), caps, headers)
            assert all((name in samples) == present for name in names)
            shells[present] = (len(samples), mf.expected_counts(Case(h), caps))
        if f.has_uncached_pbmt:
            (sampled, counts), (old_sampled, old_counts) = shells[True], shells[False]
            assert sampled == old_sampled + len(names)
            inputs = sum(name.startswith("i_") for name in names)
            added = (inputs, len(names) - inputs)
            assert counts == tuple(
                old + new for old, new in zip(old_counts, added * 2, strict=True)
            )


def test_packed_samplers(receiver):
    """Expose all struct bits to the anchored XDC patterns without field aliases."""
    f, modules = receiver
    types = {
        "i_tlb_flush": ("riscv_pkg::tlb_flush_t", (1,)),
        "i_walk_resp": ("riscv_pkg::ptw_resp_t", (1, 6)),
        "i_interrupts": ("riscv_pkg::interrupt_t", (2, 3, 4, 5)),
        "i_cache_perf_events": ("cache_perf_pkg::cache_perf_events_t", (2, 3, 5)),
        "o_l1d_perf_events": ("cache_perf_pkg::cache_instance_perf_events_t", (3,)),
        "o_l1i_perf_events": ("cache_perf_pkg::cache_instance_perf_events_t", (3,)),
        "o_cm_l2_perf_events": ("cache_perf_pkg::cache_instance_perf_events_t", (5,)),
        "o_cm_l2_write_perf_events": (
            "cache_perf_pkg::cache_write_perf_events_t",
            (5,),
        ),
        "o_vtox_complete": ("riscv_pkg::fu_complete_t", (6,)),
    }
    for h in range(1, 7):
        raw, banks, _, _, _ = mf.render(Case(h), f, modules)
        for name, (typ, views) in types.items():
            if h not in views:
                continue
            direction = "input" if name.startswith("i_") else "output"
            vector = f"logic [$bits({typ})-1:0]"
            assert banks[name] == (direction, "sys", "pos", vector)
            if direction == "input":
                assert f".{name}({name}_q)" in raw
            else:
                assert f"{typ} {name}_d;" in raw
                assert f".{name.replace('o_cm_', 'o_')}({name}_d)" in raw


def test_snapshot_identity(tmp_path):
    """Both project and checkpoint handles must resolve to the right top and part."""
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/audit.tcl
proc current_design {} {return $::handle}
proc get_property {key obj} {
    return [dict get [dict create NAME $obj TOP $::top PART $::part] $key]
}
proc get_cells {args} {error reached_blackbox_check}
set device xcux35-vsva1365-3-e
foreach handle {design_1 checkpoint_mapped h1_fetch} {
    foreach {top part ok} [list h1_fetch $device 1 wrong $device 0 {} $device 0 \
            h1_fetch xcux35-vsva1365-2-e 0 h1_fetch {} 0] {
        catch {oq::snapshot {h 1 top h1_fetch} {}} reason
        if {$ok && $reason ne "reached_blackbox_check"} {error $reason}
        if {!$ok && ![string match "design identity*" $reason]} {error $reason}
    }
}
""",
    )


def test_clock_connectivity(tmp_path):
    """Exercise the source, direct port, net and divider as independent witnesses."""
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/audit.tcl
set spec {sys {i_clk 3.103030303} prog {prog_buf/O generated}}
set props {
    sys {PERIOD 3.103 WAVEFORM {0.000 1.551} SOURCE_PINS i_clk}
    prog {PERIOD 12.412 WAVEFORM {0.000 6.206} MASTER_CLOCK sys}
    prog_buf {REF_NAME BUFGCE_DIV BUFGCE_DIVIDE 4}
    CE {REF_NAME VCC} CLR {REF_NAME GND}
}
set clocks {all {sys prog} port sys net sys I sys O prog}
proc get_property {key obj} {
    if {$key eq "NAME"} {return $obj}
    return [dict get $::props $obj $key]
}
proc get_clocks {args} {
    if {![llength $args]} {return [dict get $::clocks all]}
    if {"-of_objects" in $args} {return [dict get $::clocks [lindex $args end]]}
    return [lindex $args end]
}
proc get_ports {args} {
    if {[lindex $args end] ne "i_clk"} {error "wrong source"}
    return port
}
proc get_nets {args} {
    if {[lindex $args end] ne "port"} {error "untyped port"}
    return net
}
proc oq::C {name} {return $name}
proc oq::pin {cell ref} {return $ref}
proc oq::driver {pin} {return $pin}
proc get_cells {args} {return [lindex $args end]}
oq::checkClocks $spec
foreach {key value} {all prog port {} port prog net {} net {sys prog} I prog O sys} {
    set old $clocks
    dict set clocks $key $value
    if {![catch {oq::checkClocks $spec}]} {error "accepted $key $value"}
    set clocks $old
}
foreach {obj key value} {
    sys SOURCE_PINS {} sys SOURCE_PINS other sys PERIOD 6.206 sys WAVEFORM {0 1.8}
    prog MASTER_CLOCK other prog PERIOD 12.410 prog_buf BUFGCE_DIVIDE 2
} {
    set old $props
    dict set props $obj $key $value
    if {![catch {oq::checkClocks $spec}]} {error "accepted $obj $key $value"}
    set props $old
}
""",
    )


def test_sampler_edges(tmp_path):
    """Require path evidence even when Vivado omits the primitive inversion flag."""
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/audit.tcl
set rise {Requirement: 3.103ns  (sys rise@3.103ns - sys rise@0.000ns)}
set fall {Requirement: 0.000ns  (tck fall@25.000ns - tck fall@25.000ns)}
set mixed {Requirement: 1.551ns  (sys fall@1.551ns - sys rise@0.000ns)}
foreach {edge good bad valid invalid} [list pos $rise $fall {0 false 1'b0} {1 true 1'b1} \
                                          neg $fall $rise {1 true 1'b1} {0 false 1'b0}] {
    foreach inv [linsert $valid 0 {}] {
        oq::samplerEdge sample $edge $inv $good
        foreach detail [list $bad $mixed {}] {
            if {![catch {oq::samplerEdge sample $edge $inv $detail}]} {error $detail}
        }
    }
    foreach inv [concat $invalid {1'bx 2 unknown}] {
        if {![catch {oq::samplerEdge sample $edge $inv $good}]} {error $inv}
    }
}
""",
    )


def test_io_path_groups(tmp_path):
    """A reordered report must still prove both delays on every sampler path."""
    subprocess.run(["tclsh", mf.HERE / "tests/io_paths.tcl"], cwd=tmp_path, check=True)


@pytest.mark.parametrize(
    "ddr,alias,address_bits", [(30, True, 0), (31, False, 0), (31, True, 2)]
)
def test_short_observations(receiver, ddr, alias, address_bits):
    """Swap, current-valid, enable and wrong-edge substitutions must fail."""
    _, modules = receiver
    f = Features(has_ddr31_alias=alias)
    for trap in (True, False):
        for pairing in (None, 0, 1):
            c = Case(1, trap=trap, pairing=pairing, ddr=ddr)
            caps = replace(f, has_pairing=pairing is not None)
            raw, ports, ledger, defines, _ = mf.render(c, caps, modules)
            text = mf.preprocess(raw, defines)
            assert len(ports) == 71
            for prefix in ("u", "c"):
                assert ports[f"o_{prefix}_instr_valid_next"] == (
                    "output",
                    "sys",
                    "pos",
                    "logic",
                )
            assert ("o_pa_valid_copy" in ledger["u_immu"]["opens"]) == trap
            assert mf.expected_counts(c, caps) == (
                31 + trap,
                40 - trap,
                735 + trap,
                1033 - 4 * trap + 12 * caps.has_pairing + address_bits,
            )
            for old, new in (
                ("o_instr_valid_next(o_u_", "o_instr_valid_next(o_c_"),
                ("<= o_c_instr_valid_next_d;", "<= o_instruction_valid_d;"),
                ("o_u_instr_valid_next_q <=", "if (enable) o_u_instr_valid_next_q <="),
                ("posedge i_clk", "negedge i_clk"),
            ):
                with pytest.raises(ValueError):
                    mf.ports(c, caps, text.replace(old, new, 1))


def test_bus_banks(receiver, tmp_path):
    """Render every clock branch without running a vendor command."""
    f, modules = receiver
    for c in (c for c in matrix() if c.h == 7):
        raw, banks, _, defs, _ = mf.render(c, f, modules)
        assert f".CLK_FREQ_HZ({c.frequency})" in raw
        counts = Counter((clk, edge) for _, clk, edge, _ in banks.values())
        assert counts == Counter(
            {
                ("sys", "pos"): 63 + 8 * c.dual,
                ("prog", "pos"): 4 + 2 * c.dual,
                ("free", "pos"): 3 + c.por + c.dual,
                ("tck", "pos"): 7,
                ("tck", "neg"): 2,
                ("tx", "pos"): 2,
                ("rx", "pos"): 3,
                ("pcs", "pos"): 6 * c.dual,
            }
        )
        text = mf.preprocess(raw, defs)
        with pytest.raises(ValueError):
            mf.ports(
                c, f, text.replace("negedge i_dtm_bscan_tck", "posedge i_dtm_bscan_tck")
            )
        (tmp_path / "ports").write_bytes(
            mf.lines([f"{d} {n} {clk} {e}" for n, (d, clk, e, _) in banks.items()])
        )
        run_tcl(
            tmp_path,
            f"""
set spec [clock_spec {{h 7 div {c.div} dual {int(c.dual)} split {int(c.split)}}}]
proc read_xdc {{path}} {{return}}
cd $here
set body [read [open clock.tcl]]
cd {{{tmp_path}}}
eval [string map [list "source io.tcl" "source $here/io.tcl"] $body]
""",
        )
        path = tmp_path / "shell.xdc"
        xdc = path.read_text()
        assert xdc.count("create_clock -name") == 5 + c.split + c.dual
        assert xdc.count("-clock_fall") == 4
        assert xdc.count(" -min ") == xdc.count(" -max ") == len(banks)
        assert xdc.count(" -divide_by 4 ") == 1
        assert ("-name core " in xdc) == c.split and ("-name pcs " in xdc) == c.dual
        assert f"-name sys -period {mf.PERIOD[c.div]}" in xdc
        path.unlink()


def test_tcl_libraries_and_clock_headers(tmp_path):
    """Check all libraries for Tcl syntax, anchored roots and malformed projections."""
    text = run_tcl(
        tmp_path,
        r"""
foreach lib {scan queries boundary gray levels reset bus fetch dispatch memory cache vector_memory vrf execute partition audit calibration} {
    source $here/$lib.tcl
}
foreach path {platform/soc/gen_memory_cdc.memory_cdc platform/soc/gen_memory_cdc/memory_cdc} {
    if {![regexp [format {^%s(/|$)} [oq::rootOf MEM]] $path]} {error $path}
}
foreach path {platform/soc/gen_memory_cdc_bypass platform/soc/gen_memory_cdc.memory_cdc_bypass} {
    if {[regexp [format {^%s(/|$)} [oq::rootOf MEM]] $path]} {error $path}
}
if {[regexp [format {^%s(/|$)} [oq::rootOf DMA]] platform/soc/gen_dma_cdc.dma_cdc]} {error "missing tier"}
foreach row {{2 7 h7_bus 0 1 1 0} {2 7 h7_bus 0 x 0 1 1} {2 7 h7_bus 0 0 0 3 0} {2 4 h4_cache 1 0 0 1 0}} {
    if {![catch {validate_case_projection $row x} message] ||
        $message ni {{settings length} {non-binary setting} {case header} {h7 branch on other top}}} {error $message}
}
set f [open bad w]
puts $f "1\n2\n"
close $f
if {[llength [rows bad]]!=3} {error "trailing record lost"}
puts [oq::quote {gen_x[4].thing}]
""",
    )
    assert r"gen_x\[4\]\.thing" in text


@pytest.mark.parametrize(
    "split,dual,groups,bits",
    [(0, 0, 16, 140), (1, 0, 38, 208), (0, 1, 40, 344), (1, 1, 62, 412)],
)
def test_gray_inventory(tmp_path, split, dual, groups, bits):
    """Execute the real expansion with a synthetic exact first-stage pin set."""
    script = r"""
source $here/queries.tcl
source $here/boundary.tcl
source $here/gray.tcl
set oq::install 0
proc oq::names {items} {return [lsort -unique $items]}
proc oq::P {re} {return $::oq::grayPins}
proc oq::gray {parent role width a b nic} {
    variable grayCount
    variable grayPins
    incr grayCount
    for {set i 0} {$i<$width} {incr i} {lappend grayPins $parent/$role/$i}
}
oq::grayInventory SPLIT DUAL
puts "$oq::grayCount [llength $oq::grayPins]"
proc oq::P {re} {return [lrange $::oq::grayPins 1 end]}
if {![catch {oq::grayInventory SPLIT DUAL} problem] || ![string match "gray membership*" $problem]} {error "lost Gray bit"}
"""
    assert (
        run_tcl(
            tmp_path, script.replace("SPLIT", str(split)).replace("DUAL", str(dual))
        ).strip()
        == f"{groups} {bits}"
    )


def test_level_depth_and_lock(tmp_path):
    """Bind the two two-stage selectors and only the three-stage reply."""
    output = run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/boundary.tcl
source $here/gray.tcl
source $here/levels.tcl
set oq::grayPins {}
proc oq::level {path first n a b limit {depth 2}} {
    puts "$path $first $n $a $b $limit $depth"
    return {}
}
proc oq::mail {args} {return {}}
proc oq::P {re} {return {}}
proc oq::reg {args} {return cell}
proc oq::direct {args} {}
oq::levels 0 1
""",
    )
    for key in (
        "fault_sync 0 2 rx tx 3.0 2",
        "startup_request 0 1 tx rx 3.0 2",
        "startup_reply 0 1 rx tx 3.0 3",
        "nic_1g/u_phy_status_sync 2 1 free sys 3.0 2",
    ):
        assert key in output


# A flat netlist behind the Vivado queries, so the reset audits resolve cells,
# pins and drivers by their mapped names. A net is named by its driving pin.
NETLIST = r"""
foreach lib {queries boundary gray levels reset} {source $here/$lib.tcl}
set oq::install 0
set oq::soc platform/soc
set timed {}
set limits {}
proc oq::timed {id src dst a b limit} {lappend ::timed [list $dst $a $b $limit]}
proc oq::limit {src dst limit} {lappend ::limits [list $src $dst]}
proc cell {name type {clock {}}} {
    set ::type($name) $type
    set ::clock($name) $clock
    set ::async($name) [expr {$clock ne {}}]
}
proc wire {from to} {set ::driver($to) $from}
proc flops {base count clock {type FDCE}} {
    for {set i 0} {$i < $count} {incr i} {
        cell ${base}_reg\[$i\] $type $clock
        if {$i} {wire ${base}_reg\[[expr {$i-1}]\]/Q ${base}_reg\[$i\]/D}
    }
}
proc option {words key} {
    set i [lsearch -exact $words $key]
    return [expr {$i < 0 ? {} : [lindex $words [expr {$i+1}]]}]
}
proc get_cells {args} {
    set pins [option $args -of_objects]
    if {[llength $pins]} {return [lmap pin $pins {file dirname $pin}]}
    return [lsearch -all -inline -regexp [array names ::type] [option $args -regexp]]
}
proc get_nets {args} {
    return [lmap pin [option $args -of_objects] {
        expr {[info exists ::driver($pin)] ? $::driver($pin) : $pin}
    }]
}
proc get_pins {args} {
    set filter [option $args -filter]
    set from [option $args -of_objects]
    switch $filter {
        {DIRECTION == OUT} {return $from}
        {DIRECTION == IN} {
            return [lmap pin [array names ::driver] {
                if {$::driver($pin) ni $from} {continue}
                set pin
            }]
        }
    }
    return [lmap cell $from {string cat $cell / [lindex $filter end]}]
}
proc get_clocks {args} {
    set pin [option $args -of_objects]
    return [expr {$pin eq {} ? [lindex $args end] : $::clock([file dirname $pin])}]
}
proc get_property {key object} {
    switch $key {
        NAME {return $object}
        REF_NAME {return $::type($object)}
        ASYNC_REG {return $::async($object)}
        REF_PIN_NAME {return [file tail $object]}
        PERIOD {return 3.0}
        default {error $key}
    }
}
proc all_fanout {args} {return use/D}
"""


def test_reset_hold_synchronizers(tmp_path):
    """Resolve all twelve packed hold synchronizers and reject a broken one."""
    output = run_tcl(
        tmp_path,
        NETLIST
        + r"""
set gen platform/soc/gen_clock_resets.
proc build {} {
    foreach name {type clock async driver} {array unset ::$name}
    foreach {hold a b} {
        fabric_hold_a sys core core_hold_soc sys core
        fabric_hold_b core sys core_hold_cpu core sys
    } {
        foreach {bank clock} [list observe_q $b req_sync_q $b ack_sync_q $a] {
            flops $::gen$hold/$bank 2 $clock
        }
    }
}
proc audit {} {
    set ::timed {}
    oq::resetHolds {platform/soc/gen_clock_resets[./]} 2.4
}
proc rejects {pattern} {
    if {![catch audit problem] || ![string match $pattern $problem]} {
        error "expected $pattern got $problem"
    }
}
build
audit
foreach row $timed {puts [join $row " "]}
# The generic level helper expects a nested cdc_sync and finds no such cell.
if {![catch {oq::level ${gen}fabric_hold_a/observe 0 1 sys core 2.4} problem] ||
    ![string match "missing cell*" $problem]} {error $problem}
foreach bank [lmap name [array names type {*\[0\]}] {string range $name 0 end-7}] {
    set first ${bank}_reg\[0\]
    set second ${bank}_reg\[1\]
    set async($second) 0
    rejects "ASYNC_REG *"
    build
    set clock($first) [expr {$clock($first) eq "sys" ? "core" : "sys"}]
    rejects "wrong clock *"
    build
    wire $first/Q tap/I0
    rejects "* successor membership differs*"
    build
    cell lut LUT2
    wire lut/O $second/D
    rejects "driver *"
    build
    unset type($second)
    rejects "missing cell*"
    build
    cell ${bank}_reg\[2\] FDCE $clock($first)
    rejects "* membership differs*"
    build
}
audit
""",
    ).splitlines()
    expected = []
    for hold, a, b in (
        ("fabric_hold_a", "sys", "core"),
        ("core_hold_soc", "sys", "core"),
        ("fabric_hold_b", "core", "sys"),
        ("core_hold_cpu", "core", "sys"),
    ):
        for bank, launch, capture in (
            ("observe_q", a, b),
            ("req_sync_q", a, b),
            ("ack_sync_q", b, a),
        ):
            path = f"platform/soc/gen_clock_resets.{hold}/{bank}_reg"
            expected += [
                f"{path}[0]/D {launch} {capture} 2.4",
                f"{path}[1]/D {capture} {capture} -",
            ]
    assert output == expected


@pytest.mark.parametrize(
    "split,counts",
    [
        (0, {"sys": 3, "prog": 2, "tck": 2}),
        (1, {"core": 3, "sys": 2, "prog": 2, "tck": 2}),
    ],
)
def test_power_on_sinks(tmp_path, split, counts):
    """Bound every power-on sink, including the first core stage in both clock modes."""
    output = run_tcl(
        tmp_path,
        NETLIST
        + r"""
set split SPLIT
set cpu [expr {$split ? "core" : "sys"}]
set main platform/soc/gen_power_on_reset.u_power_on_
cell gnd GND
cell i_power_on_rst_q_reg FDPE free
set first ${main}core/stage_q_reg\[0\]\[0\]
set second ${main}core/stage_q_reg\[1\]\[0\]
cell $first FDRE $cpu
cell $second FDRE $cpu
wire i_power_on_rst_q_reg/Q $first/D
wire $first/Q $second/D
set chains [list ${main}div4 prog ${main}tck tck platform/soc/gen_soc_power_on.preset sys]
if {$split} {lappend chains platform/soc/gen_cpu_power_on.preset core}
foreach {base domain} $chains {
    flops $base/chain_q 2 $domain FDPE
    wire gnd/G $base/chain_q_reg\[0\]/D
    foreach i {0 1} {wire i_power_on_rst_q_reg/Q $base/chain_q_reg\[$i\]/PRE}
}
oq::powerOn [dict create split $split has_reset_hold 1]
set bounded [lmap row $limits {lindex $row 1}]
oq::same "power-on loads" $bounded [lmap pin [array names driver] {
    if {$driver($pin) ne "i_power_on_rst_q_reg/Q"} {continue}
    set pin
}]
foreach row $timed {
    lassign $row pin from to limit
    if {$pin in $bounded} {puts "$to $pin"}
}
""".replace("SPLIT", str(split)),
    ).splitlines()
    sinks = [line.split(maxsplit=1) for line in output]
    assert Counter(clock for clock, _ in sinks) == counts
    first = "platform/soc/gen_power_on_reset.u_power_on_core/stage_q_reg[0][0]/D"
    assert ["core" if split else "sys", first] in sinks


def test_restricted_queries(tmp_path):
    """Reject empty selectors and duplicates even when the endpoint count agrees."""
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
proc get_property {key list} {
    if {$key in {NAME ENDPOINT_PIN}} {return $list}
    if {$key eq "REQUIREMENT"} {return 3.103}
    return -0.125
}
proc get_timing_paths {args} {
    set n [llength [lindex $args end]]
    if {[lindex $args [expr {[lsearch -exact $args -max_paths]+1}]] != $n+1 ||
        [lindex $args [expr {[lsearch -exact $args -nworst]+1}]] != 1 ||
        "-no_report_unconstrained" ni $args} {error "limits"}
    return $::paths
}
set paths {X Y}
foreach kind {max min} {
    oq::measure live $kind src {I O} {X Y}
    foreach paths {{X Y extra} {X Y2} {X X} {Y} {}} {
        if {![catch {oq::measure live $kind src {I O} {X Y}} err] ||
            ![regexp {membership|saturated} $err]} {error "unexpected $err"}
    }
    set paths {X Y}
    foreach {src via} {{} {I O} src {I {} O}} {
        if {![catch {oq::measure live $kind $src $via {X Y}} err] ||
            ![string match "missing *" $err]} {error $err}
    }
    oq::measure live $kind src {I O} {X Y}
}
oq::ordered arm {C Q I O CE} {C Q I O CE}
if {![catch {oq::ordered arm {C Q O I CE} {C Q I O CE}} err] ||
    ![string match "WRONG_ORDERED_ARC*" $err]} {error $err}
""",
    )


def test_fetch_pc_paths(tmp_path):
    """Count the key's reach into each PC register and time only what it reaches."""
    out = run_tcl(
        tmp_path,
        r"""
source $here/fetch_pc_paths.tcl
set if hart/cpu_inst/if_stage_inst
set ::flops [list $if/u_immu/key_va_q_reg\[11\] $if/u_immu/key_va_q_reg\[12\] \
    $if/u_immu/key_va_q_reg\[13\]_rep__0 $if/u_immu/key_va_q_reg\[14\] \
    $if/pc_controller_inst/pc_q_reg\[0\] $if/pc_controller_inst/pc_q_reg\[1\]_rep \
    $if/pc_controller_inst/pc_even_btb_idx_q_reg\[0\] other/pc_q_reg\[0\]]
proc get_cells {args} {
    if {"-of_objects" in $args} {
        return [list $::if/u_immu/lut $::if/pc_controller_inst/carry hart/lut]
    }
    set filter [lindex $args end]
    if {![regexp {NAME =~ \*([a-z0-9_]+)\*} $filter -> stem]} {error "filter $filter"}
    return [lsearch -all -inline $::flops *$stem*]
}
proc get_property {key object} {
    if {$key eq "NAME"} {return $object}
    set path [dict get {
        keyed {LOGIC_LEVELS 5 DATAPATH_DELAY 1.5 STARTPOINT_PIN key/C ENDPOINT_PIN pc/D}
        any {LOGIC_LEVELS 7 DATAPATH_DELAY 2.5 STARTPOINT_PIN other/C ENDPOINT_PIN pc/D}
    } $object]
    if {[dict exists $path $key]} {return [dict get $path $key]}
    # The one property left is the path's margin.
    return [expr {$object eq "keyed" ? -0.25 : -0.5}]
}
proc get_pins {args} {
    return [lmap cell [lindex $args [expr {[lsearch -exact $args -of_objects] + 1}]] {
        string cat $cell /D
    }]
}
proc all_fanin {args} {
    if {[string match {*/pc_q_reg\[0\]/D} [lindex $args end]]} {
        return [list i_port $::if/u_immu/key_va_q_reg\[13\]_rep__0/C]
    }
    return [list $::if/u_immu/key_va_q_reg\[11\]/C]
}
proc get_timing_paths {args} {
    if {"-from" in $args} {
        set from [lindex $args [expr {[lsearch -exact $args -from] + 1}]]
        if {[llength $from] != 3} {error "key startpoints $from"}
        return keyed
    }
    return any
}
proc report_timing {args} {return "TIMING [dict get $args -of_objects]"}
puts [join [fetch_pc_paths::report] \n]
proc open_checkpoint {name} {}
fetch_pc_paths::main design.dcp report.txt
if {![catch {fetch_pc_paths::main design.dcp report.txt}]} {error "overwrote a report"}
set ::flops {}
if {![catch {fetch_pc_paths::report} message]} {error "missing key accepted"}
puts $message
""",
    )
    lines = out.splitlines()
    assert lines[0] == "key_va_q[14:12] flip-flops: 3"
    assert lines[1] == "pc_q: 1 of 2 D pins have the key in their fanin"
    keyed, anywhere = lines[2].split(", "), lines[3].split(", ")
    assert keyed[:2] == ["  from the key: levels 5", "delay 1.5"]
    assert keyed[2].endswith(" -0.25")
    assert keyed[3:] == [
        "key/C -> pc/D",
        "cells u_immu=1 pc_controller_inst=1 other=1",
    ]
    assert anywhere[:2] == ["  from anywhere: levels 7", "delay 2.5"]
    assert anywhere[2].endswith(" -0.5") and anywhere[3] == "other/C -> pc/D"
    assert lines[4] == "pc_even_btb_idx_q: 0 of 1 D pins have the key in their fanin"
    assert lines[5].startswith("  from anywhere:")
    assert lines[6:8] == [
        "pc_even_dir_idx_q: no flip-flops",
        "o_realign_allowed: no flip-flops",
    ]
    assert lines[8:10] == ["== pc_q from the key ==", "TIMING keyed"]
    assert lines[-1] == "no u_immu/key_va_q[14:12] flip-flops in this design"
    assert (tmp_path / "report.txt").read_text().splitlines() == lines[:10]


def test_fetch_pc_paths_dispatch(tmp_path):
    """Only a batch run of the file itself takes a checkpoint from argv."""
    out = run_tcl(
        tmp_path,
        r"""
set script [file join $here fetch_pc_paths.tcl]
namespace eval rdi {}
proc version {args} {return "Vivado v2025.2"}
proc open_checkpoint {name} {error "opened $name"}
proc try_source {mode caller args} {
    set ::rdi::mode $mode
    set ::argv0 $caller
    set ::argv $args
    if {[catch {uplevel #0 [list source $::script]} message]} {
        puts $message
    } else {
        puts "defined [llength [info commands fetch_pc_paths::report]]"
    }
    namespace delete fetch_pc_paths
}
try_source batch $script
try_source batch $script desgin.dpc report.txt
try_source batch $script report.txt design.dcp
try_source batch $script design.dcp report.txt
try_source tcl $script design.dcp
try_source tcl $script
try_source gui $script design.dcp
try_source batch driver.tcl
try_source batch driver.tcl some.txt
try_source batch driver.tcl design.dcp report.txt
try_source batch /elsewhere/fetch_pc_paths.tcl design.dcp
try_source tcl session.tcl design.dcp
try_source gui session.tcl design.dcp
cd $here
try_source batch fetch_pc_paths.tcl design.dcp
""",
    )
    needs = "fetch_pc_paths.tcl needs -tclargs <design.dcp> [report.txt] in batch mode"
    assert out.splitlines() == [
        f'{needs}, got ""',
        f'{needs}, got "desgin.dpc report.txt"',
        f'{needs}, got "report.txt design.dcp"',
        "opened design.dcp",
        *["defined 1"] * 9,
        "opened design.dcp",
    ]
    # Outside Vivado the file only defines its procedures.
    plain = subprocess.run(
        ["tclsh", mf.HERE / "fetch_pc_paths.tcl", "design.dcp"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert (plain.returncode, plain.stdout, plain.stderr) == (0, "", "")


def test_independent_reopen(tmp_path):
    """Verification must visit both untouched checkpoints without installing constraints."""
    for phase in ("synth", "mapped"):
        folder = tmp_path / "maps" / phase
        folder.mkdir(parents=True)
        (folder / "history.tsv").write_text(phase)
    result = run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
set cfg {action verify h 7 div 2 split 1 dual 1 por 1 effective_keys 2 width 256 misses 8 beat 64 trap 0}
set root [pwd]
set spec [clock_spec $cfg]
proc open_checkpoint {name} {set ::phase [file rootname $name]; puts $name}
proc close_project {} {puts closed}
proc oq::snapshot {cfg spec} {
    variable phase
    if {$phase ne $::phase || $phase ne [read [open history.tsv]] ||
        $phase ne [file tail [pwd]] || ![dict exists $spec pcs]} {error mismatch}
}
proc oq::discover {h} {if {$h!=7} {error $h}}
proc oq::verify {h split clocks args} {puts [join $clocks ,]}
source $here/run.tcl
if {![file exists COMPLETE] || [file exists DISCOVERED]} {error marker}
""",
    )
    clocks = "sys,prog,tck,tx,rx,free,core,pcs"
    assert result.splitlines() == [
        "synth.dcp",
        clocks,
        "closed",
        "mapped.dcp",
        clocks,
        "closed",
    ]


def test_vrf_write_enables(tmp_path):
    """Match combined write pins exactly and split enables by RAM."""
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/vrf.tcl
proc get_cells {flag pins} {
    if {$flag ne "-of_objects"} {error $flag}
    return [lsort -unique [lmap p $pins {file dirname $p}]]
}
proc get_property {key objects} {
    switch $key {
        NAME {return $objects}
        REF_NAME {return RAMB36E2}
        REF_PIN_NAME {
            if {[llength $objects] == 1} {return [file tail [lindex $objects 0]]}
            return [lmap p $objects {file tail $p}]
        }
        default {error $key}
    }
}
set scope {vrf/gen_w\[0\][./]}
set a {vrf/gen_w[0].mem_reg_1_0}
set b {vrf/gen_w[0].mem_reg_1_1}
set both [list $a/ENBWREN $b/ENBWREN]
set bytes [list $a/WEBWE\[0\] $a/WEBWE\[1\] $b/WEBWE\[0\]]
set oq::bindings [dict create wr $both strobe $bytes read $a/ENARDEN]
set wr [oq::ramPins wr $scope we]
set be [oq::ramPins strobe $scope be]
oq::vrfByteUnion split $wr $be
oq::vrfByteUnion combined $be [lreverse $be]
foreach {key role} {read we wr be} {
    if {![catch {oq::ramPins $key $scope $role}]} {error "$key accepted as $role"}
}
foreach {en pins} [list $wr [lrange $be 0 1] [lrange $wr 0 0] $be \
        $be [lrange $be 1 end] $wr [list $a/WEA $b/WEA] [concat $wr $be] $be] {
    if {![catch {oq::vrfByteUnion bad $en $pins}]} {error "accepted $en / $pins"}
}
""",
    )


def test_ram_ports_and_clocks(tmp_path):
    """Resolve actual primitive ports and preserve programming and runtime clocks."""
    output = run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/bus.tcl
proc get_cells {args} {return ram}
proc get_property {key obj} {
    if {$key eq "REF_NAME"} {return RAMB36E2}
    return $obj
}
proc oq::pin {cell clock} {return $clock}
proc oq::clockOf {pin} {return [dict get $::assignment $pin]}
set assignment {CLKARDCLK prog CLKBWRCLK sys}
foreach pins {{{WEA[0]} {WEBWE[7]}} {{WEBWE[0]} {WEA[1]}}} {
    set clocks {}
    foreach pin $pins {lappend clocks [oq::ramClock $pin]}
    puts $clocks
}
if {![catch {oq::ramClock ENARDEN} error] || ![string match "write pin*" $error]} {error $error}
""",
    )
    assert output.splitlines() == ["prog sys", "sys prog"]


def test_dtm_bounds(tmp_path):
    """Keep short toggle constraints distinct from bundled request and reply data."""
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/boundary.tcl
set oq::install 1
proc oq::reg {name} {return $name}
proc oq::seqClock {args} {}
proc oq::direct {args} {}
proc oq::asyncFF {args} {}
proc oq::pin {cell pin} {return $cell/$pin}
proc oq::fast {a b} {return $::period}
proc oq::K {name} {return $name}
proc oq::vectorFD {name width} {return [lrepeat $width $name]}
proc oq::find {args} {return {}}
proc oq::limit {src dst value} {lappend ::bounds $value}
proc oq::holdCut {a b} {if {$a ne "tck" || $b ni {core sys}} {error $a}}
foreach period {3.103030303 6.206060606} {
    foreach cpu {sys core} {
        set bounds {}
        oq::dtm $cpu
        if {[llength $bounds]!=6} {error $bounds}
        foreach limit $bounds factor {0.8 0.8 0.8 0.8 1.5 1.5} {
            if {abs($limit-$factor*$period)>1e-9} {error $bounds}
        }
    }
}
""",
    )


def test_skew_identity(tmp_path):
    """Require a measured result for each independent skew ID."""
    (tmp_path / "skew_groups.tsv").write_text(
        "one\t0\ttx\tsys\ta\tfirst/D\t3\t3\ntwo\t0\trx\tsys\tb\tsecond/D\t3\t3\n"
    )
    run_tcl(
        tmp_path,
        r"""
source $here/queries.tcl
source $here/gray.tcl
proc require_skew_coverage {args} {}
set first "Id: 1\nset_bus_skew -from a -to first 3.000\nSlack (MET) : 0.012ns"
set second "Id: 2\nset_bus_skew -from b -to second 3.000\nSlack (MET) : 0.010ns"
proc check {body} {
    set f [open skew.rpt w]
    puts $f $body
    close $f
    oq::auditSkew
}
check "$first\n$second"
foreach bad [list $first "$first\n$first" "$first\n[string map {MET VIOLATED} $second]" \
        "$first\n[string map {second first} $second]" "$first\n[string map {3.000 3.005} $second]"] {
    if {![catch {check $bad}]} {error "lost skew ID"}
}
check "$first\n$second"
""",
    )


def test_msg_config_exact_ids(tmp_path):
    """Promote only exact bracketed Synth message IDs so longer IDs stay unchanged."""
    output = run_tcl(
        tmp_path,
        r"""
proc validate_case_projection {fields approval} {
    return {action discover h 4 top h4_cache split 0 dual 0 por 0 div 2 has_reset_hold 0}
}
proc rows {path} {return {2 4 h4_cache 0 0 0 2 0}}
proc version {args} {
    if {$args eq "-short"} {return "2025.2"}
    return "Vivado v2025.2 (64-bit)\nSW Build 6299465"
}
proc set_param {args} {}
proc source {args} {}
proc set_msg_config {args} {
    if {[llength $args] != 4 || [lindex $args 0] ne "-id" ||
        [lindex $args 2] ne "-new_severity" || [lindex $args 3] ne "ERROR"} {
        error "unexpected set_msg_config args: $args"
    }
    set pat [lindex $args 1]
    foreach other {[Synth 8-6057] [Synth 8-3240] [Synth 8-3249]} {
        if {[string first $pat $other] != -1} {
            error "message ID $pat matches $other"
        }
    }
    lappend ::msg_ids $pat
}
proc create_project {args} {error reached_create_project}
set msg_ids {}
if {![catch {main [string repeat 0 64]} reason] || $reason ne "reached_create_project"} {
    error "unexpected stop: $reason"
}
puts [join $msg_ids \n]
""",
    )
    assert output.splitlines() == [
        "[Synth 8-11241]",
        "[Synth 8-6901]",
        "[Synth 8-605]",
        "[Synth 8-324]",
    ]


@pytest.mark.parametrize("scalar,threads", [("", 2), ("threads 8", 8)])
def test_flow_threads(tmp_path, scalar, threads):
    """The flow uses the plan's thread count, and two when it records none."""
    script = r"""
proc validate_case_projection {fields approval} {
    return {action discover h 4 top h4_cache split 0 dual 0 por 0 div 2 SCALAR}
}
proc rows {path} {return {}}
proc version {args} {
    if {$args eq "-short"} {return "2025.2"}
    return "Vivado v2025.2 (64-bit)\nSW Build 6299465"
}
proc set_param {name value} {error "$name $value"}
catch {main [string repeat 0 64]} reason
puts $reason
"""
    output = run_tcl(tmp_path, script.replace("SCALAR", scalar))
    assert output.splitlines() == [f"general.maxThreads {threads}"]


def check_projection(tmp_path, h, options, defines):
    """Run the flow's own checks on a case with these scalars and definitions."""
    scalars = (
        dict(h=h, split=0, dual=0, por=0, div=1, has_reset_hold=1, width=256) | options
    )
    for name, values in (
        ("settings", [2, h, TOPS[h], 0, 0, 0, 1, 1]),
        ("action", ["verify"]),
        ("variant", [f"{key} {value}" for key, value in scalars.items()]),
        ("defines", defines),
    ):
        (tmp_path / name).write_bytes(mf.lines(values))
    script = """
proc exec {args} {}
puts [validate_case_projection [rows settings] [string repeat 0 64]]
"""
    words = run_tcl(tmp_path, script).split()
    return dict(zip(words[::2], words[1::2], strict=True))


ALL = Features(**{name: True for name in Features.__dataclass_fields__})


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"rolling": 0},
        {"rolling": 1},
        {"dot_pair": 0},
        {"dot_pair": 1},
        {"bf16": 0},
        {"bf16": 1},
        {"bf16": 2},
        {"bf16": 1, "bf16_rolling": 0},
        {"zvvm_state": 0, "zvvm_tile": 1, "zvvm_int": 0, "zvvm_bf16": 1},
        {"rolling": 1, "dot_pair": 1, "bf16": 2, "bf16_rolling": 1},
    ],
)
def test_flow_accepts_option_defines(tmp_path, options):
    """The flow expects the same macros for each option as the planner writes."""
    cfg = check_projection(tmp_path, 6, options, Case(6, **options).flags(ALL)[0])
    assert {key: int(cfg[key]) for key in options} == options


@pytest.mark.parametrize(
    "h,options,macros,reason",
    [
        (6, {"zvvm_int": 1}, ["FROST_VECTOR_ZVVM_INT=0"], "floating-point options"),
        (6, {"rolling": 1}, [], "floating-point options"),
        (6, {}, ["FROST_VEC_FP_ROLLING=1"], "floating-point options"),
        (6, {"rolling": 0}, ["FROST_VEC_FP_ROLLING=1"], "floating-point options"),
        (6, {"rolling": 1}, ["FROST_VEC_FP_ROLLING=1"] * 2, "floating-point options"),
        (6, {"dot_pair": 1}, ["FROST_DOT_FP_PAIR"], "floating-point options"),
        (6, {}, ["FROST_VECTOR_ZVFH=0"], "floating-point options"),
        (6, {}, ["FROST_VECTOR_ZVVM_STATE=1"], "floating-point options"),
        (6, {"bf16": 1}, ["FROST_VECTOR_ZVFBFMIN=1"], "floating-point options"),
        (4, {"rolling": 1}, ["FROST_VEC_FP_ROLLING=1"], "h6 option on other top"),
        (2, {"rvy": 0}, ["FROST_RVY=1"], "rvy option"),
        (2, {"rvy": 1}, [], "rvy option"),
        (2, {"rvy": 2}, ["FROST_RVY=1"], "rvy option"),
        (2, {"rvy": 2}, ["FROST_RVY=1", "FROST_RVY_HYBRID=1"], "OOC_RVY"),
    ],
)
def test_flow_rejects_option_defines(tmp_path, h, options, macros, reason):
    """The flow stops when a macro and the option that sets it disagree."""
    defines = Case(h).flags(ALL)[0] + macros
    with pytest.raises(subprocess.CalledProcessError) as stopped:
        check_projection(tmp_path, h, options, defines)
    assert reason in stopped.value.stderr


@pytest.mark.parametrize("rvy", [0, 2])
def test_rvy_shells_and_flow(receiver, tmp_path, rvy):
    """Render every shell with RVY off, purecap and hybrid, and check flow rules."""
    f, modules = receiver
    for h in range(1, 10):
        c = Case(h, rvy=rvy)
        mf.render(c, f, modules)
    for beat in (32, 64):
        mf.render(Case(4, beat=beat, rvy=rvy), f, modules)
    cfg = check_projection(tmp_path, 2, {"rvy": rvy}, Case(2, rvy=rvy).flags(ALL)[0])
    assert int(cfg["rvy"]) == rvy
    cfg_h6 = check_projection(tmp_path, 6, {"rvy": rvy}, Case(6, rvy=rvy).flags(ALL)[0])
    assert int(cfg_h6["rvy"]) == rvy


@pytest.mark.parametrize(
    "scalars,build,expected",
    [
        # A source without the event registers, then the default h6 case.
        ("", "", []),
        ("has_vector_events 1", "events", ["fp.pmu.launch", "fp.pmu.refill"]),
        ("rolling 0 dot_pair 0", "", []),
        # Requested, then built without a request because the source defaults to it.
        ("rolling 1", "slices", 24),
        ("", "slices", 24),
        ("dot_pair 1", "grant", ["vector.pair.grant"]),
        ("", "grant", ["vector.pair.grant"]),
        # An option and the netlist disagree.
        ("rolling 1", "", "rolling is 1"),
        ("rolling 0", "slices", "rolling is 0"),
        ("dot_pair 1", "slices", "dot_pair is 1"),
        ("dot_pair 0", "grant", "dot_pair is 0"),
        # A missing or additional register.
        ("has_vector_events 1", "", "missing cell"),
        ("rolling 1", "fewer", "missing cell"),
        ("rolling 1", "slices more", "rolling.due expected 24 got 25"),
    ],
)
def test_executor_watches(tmp_path, scalars, build, expected):
    """Time the event and option registers, and never skip a requested option."""
    script = (
        NETLIST
        + r"""
source $here/execute.tcl
set e cpu_inst/gen_vector_unit.u_vec_unit/u_engine
proc slice {r b} {cell $::e/u_fp_exec/g_snapshot.g_bank\[$r\].g_slice\[$b\].due_local_q_reg FDRE sys}
proc fewer {} {for {set i 0} {$i < 23} {incr i} {slice [expr {$i / 8}] [expr {$i % 8}]}}
proc slices {} {fewer; slice 2 7}
proc more {} {slice 3 0}
proc events {} {foreach event {launch refill} {cell $::e/u_fp_exec/pmu_${event}_q_reg FDRE sys}}
proc grant {} {cell $::e/gen_pair_ports.fp_rd_grant_q_reg FDRE sys}
proc oq::any {id pins} {puts "$id [join $pins]"}
cell $e/unrelated_reg FDRE sys
foreach part {BUILD} {$part}
set cfg {SCALARS}
oq::fpOptions {cpu_inst/gen_vector_unit[./]u_vec_unit/u_engine} 256
"""
    )
    script = script.replace("BUILD", build).replace("SCALARS", scalars)
    if isinstance(expected, str):
        with pytest.raises(subprocess.CalledProcessError) as stopped:
            run_tcl(tmp_path, script)
        assert expected in stopped.value.stderr
        return
    watches = dict(line.split() for line in run_tcl(tmp_path, script).splitlines())
    if expected == 24:
        assert list(watches) == [
            f"rolling.due.{r}.{b}" for r in range(3) for b in range(8)
        ]
        for name, pin in watches.items():
            r, b = name.split(".")[2:]
            assert pin.endswith(f".g_bank[{r}].g_slice[{b}].due_local_q_reg/D")
        return
    assert list(watches) == expected
    assert all(pin.endswith("_q_reg/D") for pin in watches.values())


def test_discover_primitive_pins(tmp_path):
    """Resolve canonical O(N) parent nets deterministically without -segments."""
    text = (mf.HERE / "partition.tcl").read_text()
    discover = text.split("proc oq::discover {h} {", 1)[1].split("\nproc oq::", 1)[0]
    code_lines = [
        line for line in discover.splitlines() if not line.lstrip().startswith("#")
    ]
    assert "-segments" not in "\n".join(code_lines)
    script = r"""
source $here/queries.tcl
source $here/partition.tcl
array set cell_ref {
    i_rst_q_reg FDRE
    o_val_q_reg FDRE
    pc_q_reg FDRE
    sub/leaf/data_q_reg[0] FDRE
    sub/ram_reg RAM64M8
}
array set cell_pins {
    i_rst_q_reg {i_rst_q_reg/C i_rst_q_reg/Q}
    o_val_q_reg {o_val_q_reg/C o_val_q_reg/D}
    pc_q_reg {pc_q_reg/C pc_q_reg/CE}
    sub/leaf/data_q_reg[0] {sub/leaf/data_q_reg[0]/C sub/leaf/data_q_reg[0]/D sub/leaf/data_q_reg[0]/R}
    sub/ram_reg {sub/ram_reg/CLK sub/ram_reg/DOH}
}
array set pin_meta {
    i_rst_q_reg/C {C IN}
    i_rst_q_reg/Q {Q OUT}
    o_val_q_reg/C {C IN}
    o_val_q_reg/D {D IN}
    pc_q_reg/C {C IN}
    pc_q_reg/CE {CE IN}
    sub/leaf/data_q_reg[0]/C {C IN}
    sub/leaf/data_q_reg[0]/D {D IN}
    sub/leaf/data_q_reg[0]/R {R IN}
    sub/ram_reg/CLK {CLK IN}
    sub/ram_reg/DOH {DOH OUT}
}
array set pin_net {
    i_rst_q_reg/C i_clk
    i_rst_q_reg/Q i_rst_q
    o_val_q_reg/C i_clk
    o_val_q_reg/D src/bus[0]
    pc_q_reg/C i_clk
    pc_q_reg/CE <const1>
    sub/leaf/data_q_reg[0]/C sub/leaf/i_clk
    sub/leaf/data_q_reg[0]/D sub/leaf/bus[0]
    sub/leaf/data_q_reg[0]/R sub/leaf/<const0>
    sub/ram_reg/CLK sub/i_clk
    sub/ram_reg/DOH {}
}
array set net_parent {
    i_clk i_clk
    sub/i_clk i_clk
    sub/leaf/i_clk sub/i_clk
    i_rst_q i_rst_q
    src/bus[0] src/bus[0]
    sub/leaf/bus[0] src/bus[0]
    <const1> <const1>
    sub/leaf/<const0> sub/leaf/<const0>
}
proc all_registers {} {return $::reg_order}
proc get_cells {args} {return $::hard_order}
proc get_pins {args} {
    set out {}
    foreach c [lindex $args end] {
        lappend out {*}$::cell_pins($c)
    }
    return [expr {$::rev_pins ? [lreverse $out] : $out}]
}
proc get_nets {args} {
    if {"-segments" in $args} {error "forbidden -segments option"}
    set out {}
    foreach p [lindex $args end] {
        set n $::pin_net($p)
        if {$n ne "" && $n ni $out} {lappend out $n}
    }
    return $out
}
proc get_property {prop objs} {
    set out {}
    foreach o $objs {
        switch -- $prop {
            NAME {lappend out $o}
            REF_NAME {lappend out $::cell_ref($o)}
            REF_PIN_NAME {lappend out [lindex $::pin_meta($o) 0]}
            DIRECTION {lappend out [lindex $::pin_meta($o) 1]}
            PARENT {lappend out $::net_parent($o)}
            default {error "unexpected property $prop"}
        }
    }
    return $out
}
set outputs {}
foreach {dir rev reg_order hard_order} {
    run1 0 {pc_q_reg i_rst_q_reg {sub/leaf/data_q_reg[0]} o_val_q_reg} {sub/ram_reg}
    run2 1 {o_val_q_reg {sub/leaf/data_q_reg[0]} i_rst_q_reg pc_q_reg} {sub/ram_reg}
} {
    file mkdir $dir
    cd $dir
    set ::rev_pins $rev
    oq::discover 1
    cd ..
}
set f1 [open run1/primitive_pins.tsv r]
set f2 [open run2/primitive_pins.tsv r]
set t1 [read $f1]
set t2 [read $f2]
close $f1
close $f2
if {$t1 ne $t2} {error "non-deterministic primitive_pins.tsv"}
set c1 [open run1/cells.tsv r]
set c2 [open run2/cells.tsv r]
set ct1 [read $c1]
set ct2 [read $c2]
close $c1
close $c2
if {$ct1 ne $ct2} {error "non-deterministic cells.tsv"}
puts -nonewline $t1
puts "---"
puts -nonewline $ct1
# Verify empty design returns empty files cleanly.
file mkdir empty
cd empty
set ::reg_order {}
set ::hard_order {}
oq::discover 1
cd ..
if {[file size empty/primitive_pins.tsv] != 0 || [file size empty/cells.tsv] != 0} {
    error "expected empty outputs"
}
# Verify h == 5 still requires resetModel.
file mkdir h5fail
cd h5fail
set ::reg_order {pc_q_reg}
set ::hard_order {}
if {![catch {oq::discover 5} err] || ![string match "missing resetModel*" $err]} {
    error "expected missing resetModel, got: $err"
}
cd ..
"""
    output = run_tcl(tmp_path, script)
    pins_text, cells_text = output.split("---\n", 1)
    assert pins_text.splitlines() == [
        "i_rst_q_reg/C\tC\tIN\ti_clk",
        "i_rst_q_reg/Q\tQ\tOUT\ti_rst_q",
        "o_val_q_reg/C\tC\tIN\ti_clk",
        "o_val_q_reg/D\tD\tIN\tsrc/bus[0]",
        "pc_q_reg/C\tC\tIN\ti_clk",
        "pc_q_reg/CE\tCE\tIN\t<const1>",
        "sub/leaf/data_q_reg[0]/C\tC\tIN\ti_clk",
        "sub/leaf/data_q_reg[0]/D\tD\tIN\tsrc/bus[0]",
        "sub/leaf/data_q_reg[0]/R\tR\tIN\tsub/leaf/<const0>",
        "sub/ram_reg/CLK\tCLK\tIN\ti_clk",
        "sub/ram_reg/DOH\tDOH\tOUT\t",
    ]
    assert cells_text.splitlines() == [
        "i_rst_q_reg\tFDRE\tIN",
        "o_val_q_reg\tFDRE\tOUT",
        "pc_q_reg\tFDRE\tMODEL",
        "sub/leaf/data_q_reg[0]\tFDRE\tDUT",
        "sub/ram_reg\tRAM64M8\tDUT",
    ]
