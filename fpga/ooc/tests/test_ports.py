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

import subprocess
from collections import Counter
from dataclasses import replace

import pytest

from fpga.ooc import manifest as mf
from fpga.ooc.variants import Case, Features, matrix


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
    assert (ports, instances) == (1133 + 4 * int(f.has_keys), 11)
    assert overrides == 216 + int(f.has_keys) + 6 * int(f.has_vector)


def test_short_observations(receiver):
    """Swap, current-valid, enable and wrong-edge substitutions must fail."""
    _, modules = receiver
    f = Features()
    for trap in (True, False):
        for pairing in (None, 0, 1):
            c = Case(1, trap=trap, pairing=pairing)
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
                1033 - 4 * trap + 12 * caps.has_pairing,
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
