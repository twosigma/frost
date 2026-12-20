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

# Analysis-only hooks for an archived driver and a disposable checkpoint.
proc calibration_trace {text from to} {
    set path {}
    foreach line [split $text "\n"] {
        if {![regexp {\s([rf]?)  (\S+)\s*$} $line -> sense point]} {continue}
        if {![llength $path] && ($point ne $from || $sense ne "r")} {continue}
        if {[regexp {^-+$} $point]} {continue}
        lappend path "$sense:$point"
        if {$point eq $to} {return $path}
    }
    error "incomplete input-pin report"
}

proc calibration_number {s} {
    if {![regexp {^[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([Ee][+-]?[0-9]+)?$} $s] ||
        abs(double($s)) >= Inf} {error "invalid native number $s"}
    return $s
}

proc calibration_arm {arm start end a b requirement margin report} {
    set dst [dict get {cached {cached_fetch/slot_line_q_reg[0][0]/CE}
                       normal uncached_fetch/window_ready_q_reg/D} $arm]
    if {$start ne {pc_q_reg[50]/C} || $end ne $dst || $a ne "clk" || $b ne "clk"} {
        error "wrong endpoints or clock $arm"
    }
    if {[calibration_number $margin] >= 0 ||
        abs([calibration_number $requirement]-3.103030303)>0.0006} {error "wrong sign or period $arm"}
    if {[regexp -all -line {^\s*Source:\s+} $report] != 1 ||
        ![regexp {Path Type:\s+Setup\s} $report] || ![regexp {Path Group:\s+clk\s} $report] ||
        [regexp -all {rising edge-triggered cell FDRE clocked by clk\s} $report] != 2 ||
        ![regexp {Requirement:\s+3\.103ns\s+\(clk rise@3\.103ns - clk rise@0\.000ns\)} $report] ||
        [regexp -nocase {timing exception:|unconstrained} $report]} {error "unconstrained or ambiguous $arm"}
    # Digest only the ordered transitions and net aliases, excluding the
    # numerical delays and spacing. This also binds every intervening LUT.
    set expected [dict get {
        cached c029b17955fbf37d19cc7c03e926e1944b83eba54436c63777f67c27b3117513
        normal d57f02858516199cb1b865d7ac9f38dba0a05dca690401f23284e817632def5c
    } $arm]
    set trace [calibration_trace $report $start $dst]
    if {[lindex [exec sha256sum << [join $trace "\n"]] 0] ne $expected} {
        error "WRONG_ORDERED_ARC $arm"
    }
}

proc historical_fetch {} {
    if {$::has_keys ne "1"} {error "wrong keys flag"}
    set src [get_cells -quiet -hierarchical -regexp {^pc_q_reg\[50\]$}]
    if {[llength $src]!=1 || [get_property NAME [get_clocks -of_objects \
        [get_pins -of_objects $src -filter {REF_PIN_NAME == C}]]] ne "clk"} {error "PC50 clock"}
    set page [get_nets -quiet -hierarchical -regexp {^gen_head\.u_immu/same_page$}]
    set select [get_pins -quiet -hierarchical -regexp {^gen_head\.u_immu/ask_pa0_q\[31\]_i_2/O$}]
    set live [get_pins -quiet -hierarchical -regexp {^gen_head\.u_immu/ask_pa1_q\[12\]_i_2/O$}]
    set checked {}
    foreach {arm branch sink} {
        cached {cand_line_q\[1\]\[7\]_i_2} {cached_fetch/slot_line_q_reg\[0\]\[0\]/CE}
        normal {win1_err_eq_l1\[0\]_inferred_i_24__0} uncached_fetch/window_ready_q_reg/D
    } {
        set last [get_pins -quiet -hierarchical -regexp [format {^gen_head\.u_immu/%s/O$} $branch]]
        set dst [get_pins -quiet -hierarchical -regexp [format {^%s$} $sink]]
        foreach p [list $page $select $live $last $dst] {
            if {[llength $p]!=1} {error "missing or ambiguous $arm point $p"}
        }
        set paths [get_timing_paths -setup -nworst 1 -max_paths 2 -no_report_unconstrained \
            -from $src -through $page -through $select -through $live -through $last -to $dst]
        if {[llength $paths]!=1} {error "missing or saturated $arm"}
        set report [report_timing -of_objects $paths -input_pins -return_string]
        set file [open $arm.signature.rpt w]
        puts $file $report
        close $file
        calibration_arm $arm [get_property STARTPOINT_PIN $paths] [get_property ENDPOINT_PIN $paths] \
            [get_property STARTPOINT_CLOCK $paths] [get_property ENDPOINT_CLOCK $paths] \
            [get_property REQUIREMENT $paths] [get_property SLACK $paths] $report
        lappend checked $arm
    }
    if {$checked ne {cached normal}} {error "incomplete calibration"}
    close [open SIGNATURE {WRONLY CREAT EXCL}]
}

# Run only on a disposable mapped copy. Never save an altered checkpoint.
proc exception_control {checkpoint hash launch competitor sink vias} {
    if {$launch eq $competitor || [lindex [exec sha256sum $checkpoint] 0] ne $hash} {
        error "invalid exception control"
    }
    foreach mode {baseline mutant restored} {
        open_checkpoint $checkpoint
        set a [oq::single A [oq::C [oq::quote $launch]]]
        set b [oq::single B [oq::C [oq::quote $competitor]]]
        set d [oq::single D [oq::P [oq::quote $sink]]]
        set points {}
        set cut [list set_false_path -setup -from $a]
        foreach via $vias {
            set v [oq::literal $via]
            lappend cut -through $v
            lappend points $v
        }
        lappend cut -to $d
        if {$mode eq "mutant"} {{*}$cut}
        update_timing
        report_exceptions -file $mode.exceptions.rpt
        report_exceptions -coverage -file $mode.coverage.rpt
        report_exceptions -ignored -file $mode.ignored.rpt
        foreach type {exceptions coverage ignored} {
            set body [join [lsearch -all -inline -not -regexp [rows $mode.$type.rpt] \
                {^\s*(Date|Command|Host)\s*:}] "\n"]
            if {$mode eq "baseline"} {set inventory($type) $body}
            if {$mode eq "restored" && $inventory($type) ne $body} {error "restore $type"}
        }
        foreach id {Bmax Bmin unrestricted Amin} source [list $b $b * $a] kind {max min max min} {
            set via [expr {$id eq "Amin" ? $points : {}}]
            set p [oq::measure $id $kind $source $via $d]
            set value [list [get_property STARTPOINT_PIN $p] [get_property SLACK $p]]
            if {$mode eq "baseline"} {set base($id) $value}
            if {$base($id) ne $value} {error "lost competing evidence $id"}
            report_timing -of_objects $p -input_pins -file $mode.$id.rpt
        }
        set options [list -setup -nworst 1 -max_paths 2 -no_report_unconstrained -from $a]
        foreach v $points {lappend options -through $v}
        set paths [get_timing_paths {*}$options -to $d]
        if {$mode eq "mutant"} {
            set missing [expr {![llength $paths]}]
            set applied 1
            foreach name [list $launch {*}$vias $sink] {
                foreach type {exceptions coverage ignored} {
                    set found [expr {[string first $name [join [rows $mode.$type.rpt] "\n"]] >= 0}]
                    if {$found != ($type ne "ignored")} {set applied 0}
                }
            }
            if {$applied} {puts "UNAPPROVED_SETUP_EXCEPTION $cut"}
            if {$missing} {puts "MISSING_RESTRICTED_MAX $launch $vias $sink"}
            if {!$missing || !$applied} {error "inconclusive exception trial"}
        } else {
            set p [oq::single Amax $paths]
            set value [list [get_property STARTPOINT_PIN $p] [get_property ENDPOINT_PIN $p] \
                [oq::finite Amax [get_property SLACK $p]]]
            if {$mode eq "baseline"} {set original $value}
            if {$original ne $value} {error "restore mismatch"}
            report_timing -of_objects $p -input_pins -file $mode.Amax.rpt
        }
        close_project
    }
    if {[lindex [exec sha256sum $checkpoint] 0] ne $hash} {error "DCP changed"}
}
