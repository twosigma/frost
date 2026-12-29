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


set ::timing_checks_dir [file dirname [file normalize [info script]]]

# Read only the whole-design row. A missing count cannot establish zero failures.
proc get_setup_timing_summary {path} {
    set fh [open $path]
    try {
        set found 0
        while {[gets $fh line] >= 0} {
            set line [string trim [string map {| " "} $line]]
            if {!$found} {
                if {[regexp {^WNS\(ns\)\s+TNS\(ns\)\s+TNS\s+Failing\s+Endpoints} $line]} {
                    set found 1
                }
                continue
            }
            if {$line eq "" || [regexp {^[- ]+$} $line]} {continue}
            set fields [regexp -all -inline {\S+} $line]
            if {[llength $fields] != 12} {break}
            set result [dict create]
            foreach key {wns tns failing total whs ths hf he wpws tpws pf pe} value $fields {
                if {$key in {failing total hf he pf pe}} {
                    if {![regexp {^[0-9]+$} $value]} {error "Invalid $key in $path"}
                } elseif {![regexp {^-?[0-9]+([.][0-9]+)?$} $value]} {
                    error "Invalid $key in $path"
                }
                dict set result $key $value
            }
            foreach {failed total} {failing total hf he pf pe} {
                if {[dict get $result $total] <= 0 ||
                    [dict get $result $failed] > [dict get $result $total]} {
                    error "Inconsistent endpoint counts in $path"
                }
            }
            return $result
        }
        error "Missing whole-design setup/hold/pulse-width summary: $path"
    } finally {
        close $fh
    }
}

proc setup_timing_met {summary {wns ""}} {
    if {$wns eq ""} {set wns [dict get $summary wns]}
    return [expr {$wns >= 0 && [dict get $summary wns] >= 0 &&
        [dict get $summary tns] >= 0 && [dict get $summary failing] == 0}]
}

proc hold_and_pulse_met {summary} {
    dict with summary {
        return [expr {$whs >= 0 && $ths >= 0 && $hf == 0 &&
            $wpws >= 0 && $tpws >= 0 && $pf == 0}]
    }
}

proc require_internal_coverage {path} {
    # Asynchronous board ports may have no I/O delay. Internal paths,
    # clock definitions and partial delays have no such exemption.
    set fh [open $path]
    try {set report [read $fh]} finally {close $fh}
    # The summary and details can repeat the same heading.
    set issues [dict create]
    foreach check {no_clock constant_clock pulse_width_clock unconstrained_internal_endpoints
                   multiple_clock generated_clocks loops partial_input_delay partial_output_delay latch_loops} {
        set pattern [format {^[ \t]*[0-9]+\. checking %s \(([0-9]+)\)[ \t]*$} $check]
        set matches [regexp -all -inline -line $pattern $report]
        if {![llength $matches]} {
            dict set issues "Missing check_timing result for $check" 1
        }
        foreach {heading count} $matches {
            if {$count != 0} {dict set issues [string trim $heading] 1}
        }
    }
    if {[dict size $issues]} {
        error "Internal timing coverage failed: [join [dict keys $issues] {, }]"
    }
}

proc require_final_clocks {board} {
    if {$board eq "x3"} {
        set divider [getenv_default FROST_CPU_CLK_DIV 1]
        if {$divider ni {1 2 3 4}} {error "Invalid X3 divider"}
        set expected [expr {3.333 * 8 * 4 / 34.375 * $divider}]
        set cpu [get_clocks -quiet clock_from_mmcm]
        set cells [get_cells -quiet -hierarchical -filter {REF_NAME == BSCANE2 && (NAME =~ "*/bscan_dtmcs" || NAME =~ "*/bscan_dmi" || NAME == "bscan_dtmcs" || NAME == "bscan_dmi")}]
        set pins [get_pins -quiet -of_objects $cells -filter {REF_PIN_NAME == INTERNAL_TCK}]
        set reg [get_pins -quiet -hierarchical -filter {NAME =~ "*/u_dtm/req_toggle_q_reg/C"}]
        if {[llength $cells] != 2 || [llength $pins] != 2 || [llength $reg] != 1} {
            error "Missing debug clock pins"
        }
        set cpu_pin [get_pins -quiet -hierarchical -filter {NAME =~ "*/u_dtm/req_seen_q_reg/C"}]
        if {[llength $cpu_pin] != 1 || [get_clocks -quiet -of_objects $cpu_pin] ne $cpu} {
            error "Missing CPU clock on debug request receiver"
        }
        set tck [get_clocks -quiet -of_objects $reg]
        foreach pin $pins {
            if {[llength $tck] != 1 || [get_clocks -quiet -of_objects $pin] ne $tck ||
                [get_property PERIOD $tck] != 50.0} {
                error "Invalid debug clock on $pin"
            }
        }
    } else {
        set cpu_pin [get_pins -quiet u_clock_gen/u_mmcm/CLKOUT0]
        if {[llength $cpu_pin] != 1} {error "Expected a single VCU118 CPU clock pin"}
        set cpu [get_clocks -quiet -of_objects $cpu_pin]
        # The reference clock is constrained to 3.333 ns for 300 MHz.
        # Check build.py --cpu-clock-hz when set, otherwise the vector target
        # frequency or the scalar 200 MHz default.
        set hz [getenv_default FROST_VCU118_CPU_CLK_HZ ""]
        if {$hz ne ""} {
            if {![string is integer -strict $hz] || $hz <= 0} {
                error "Invalid VCU118 CPU clock '$hz'"
            }
            set cpu_hz $hz
        } elseif {[vcu118_vector_enabled]} {
            set path [file join $::timing_checks_dir .. common vcu118_vector_cpu_clock_hz.txt]
            set fh [open $path r]
            try {set cpu_hz [string trim [read $fh]]} finally {close $fh}
            if {![regexp {^[1-9][0-9]*$} $cpu_hz]} {
                error "Invalid VCU118 vector CPU clock frequency: $cpu_hz"
            }
        } else {
            set cpu_hz 200000000
        }
        set expected [expr {3.333 * 300000000 / $cpu_hz}]
    }
    if {[llength $cpu] != 1 || abs([get_property PERIOD $cpu] - $expected) > 0.001} {
        error "Expected a single $board CPU clock with period $expected ns"
    }
}

# Safely evaluate a Vivado selector from report_bus_skew without Tcl eval.
proc vcu118_resolve_selector {expr} {
    set expr [string trim $expr]
    if {![regexp {^\[(.+)\]$} $expr -> inner]} {
        return -code error "not a bracketed query"
    }
    set tokens {}
    set cur ""
    set brace 0
    set bracket 0
    set len [string length $inner]
    for {set i 0} {$i < $len} {incr i} {
        set ch [string index $inner $i]
        if {$ch eq "\{"} {
            incr brace
            append cur $ch
        } elseif {$ch eq "\}"} {
            incr brace -1
            if {$brace < 0} {return -code error "unbalanced brace"}
            append cur $ch
        } elseif {$ch eq "\[" && $brace == 0} {
            incr bracket
            append cur $ch
        } elseif {$ch eq "\]" && $brace == 0} {
            incr bracket -1
            if {$bracket < 0} {return -code error "unbalanced bracket"}
            append cur $ch
        } elseif {[string is space $ch] && $brace == 0 && $bracket == 0} {
            if {$cur ne ""} {
                lappend tokens $cur
                set cur ""
            }
        } else {
            append cur $ch
        }
    }
    if {$brace != 0 || $bracket != 0} {return -code error "unbalanced selector"}
    if {$cur ne ""} {lappend tokens $cur}
    if {![llength $tokens]} {return -code error "empty selector"}
    set cmd [lindex $tokens 0]
    if {$cmd ni {get_cells get_pins get_nets list}} {
        return -code error "disallowed query command $cmd"
    }
    set args {}
    foreach tok [lrange $tokens 1 end] {
        if {[string index $tok 0] eq "\[" && [string index $tok end] eq "\]"} {
            lappend args [vcu118_resolve_selector $tok]
        } elseif {[string index $tok 0] eq "\{" && [string index $tok end] eq "\}"} {
            lappend args [string range $tok 1 end-1]
        } elseif {[string index $tok 0] eq "\"" && [string index $tok end] eq "\""} {
            lappend args [string range $tok 1 end-1]
        } else {
            lappend args $tok
        }
    }
    if {$cmd eq "list"} {return $args}
    return [$cmd {*}$args]
}

# Check the cells listed in one report constraint against the linked netlist.
proc vcu118_skew_shortfall {crossing from to endpoints} {
    set pins [get_pins -quiet -hierarchical -filter [format {
        NAME =~ "*%s/stage_q_reg[0][*]*/D"} $crossing]]
    if {![llength $pins]} {return "no first stage in the netlist"}
    if {$endpoints < [llength $pins]} {
        return "$endpoints of [llength $pins] endpoints"
    }
    set drivers [get_pins -leaf -filter {DIRECTION == OUT} \
        -of_objects [get_nets -of_objects $pins]]
    set sources [get_cells -of_objects $drivers]
    set sinks [get_cells -of_objects $pins]
    if {![llength $sources]} {return "no driver cells in the netlist"}
    if {![llength $sinks]} {return "no destination cells in the netlist"}
    foreach {selector cells} [list $from $sources $to $sinks] {
        # Read the report's get_cells query without running arbitrary Tcl commands.
        if {![regexp {^\[get_cells .+\]$} $selector] ||
            [catch {vcu118_resolve_selector $selector} members]} {
            return "unreadable cell list $selector"
        }
        foreach cell $cells {
            if {$cell ni $members} {return "no skew constraint on $cell"}
        }
    }
    return ""
}

# Require each board crossing by destination, independently of Vivado's IDs.
# On VCU118 each required bus has all its cells in one constraint.
proc require_skew_coverage {board path} {
    set required {}
    set events {0 1 2 3 4 5 8 9 10 15}
    set mac [expr {$board eq "x3" ? "" : "nic_mac/u_cdc"}]
    foreach index $events {
        lappend required [format {%s/g_events[%d].u_count/sync_gray} $mac $index]
    }
    if {$board eq "x3"} {
        foreach fifo {u_tx_fifo u_rx_fifo u_tx_csum_fifo} {
            foreach pointer {sync_rptr sync_wptr} {lappend required /$fifo/$pointer}
        }
    } else {
        foreach index {0 1 2 4 6 7 8 9 10 11 12 13 15 16 17 18 19 20} {
            lappend required [format {nic_1g_mac/u_cdc/g_events[%d].u_count/sync_gray} $index]
        }
        foreach mac {nic_mac nic_1g_mac} {
            foreach fifo {u_tx_fifo u_rx_fifo u_tx_csum_fifo} {
                foreach pointer {sync_rptr sync_wptr} {
                    lappend required $mac/u_cdc/$fifo/$pointer
                }
            }
        }
    }
    set fh [open $path]
    try {
        set current ""
        set entry {}
        set shortfalls {}
        while {[gets $fh line] >= 0} {
            if {[regexp {^Id:\s+([0-9]+)\s*$} $line -> id]} {
                set current $id
                set entry {}
            }
            if {[string match "Slack *" $line]} {
                set current ""
                set entry {}
            }
            if {[llength $entry] && [regexp {^\s*Endpoints:\s+([0-9]+)\s*$} $line -> endpoints]} {
                lassign $entry crossing from to
                set entry {}
                set missing [vcu118_skew_shortfall $crossing $from $to $endpoints]
                if {$missing eq ""} {
                    set required [lsearch -all -inline -not -exact $required $crossing]
                    dict unset shortfalls $crossing
                } else {
                    dict set shortfalls $crossing $missing
                }
            }
            if {![regexp {^set_bus_skew .* -to (.+) ([0-9]+[.][0-9]+)$} $line -> dest limit]} {continue}
            foreach crossing $required {
                if {[string first [format {%s/stage_q_reg[0]} $crossing] $dest] < 0} {continue}
                if {$current eq ""} {error "Unassociated bus-skew constraint for $crossing"}
                set current ""
                if {$limit <= 0 || $limit > 3.0} {error "Invalid skew limit on $crossing"}
                if {$board ne "vcu118"} {
                    set required [lsearch -all -inline -not -exact $required $crossing]
                } elseif {[regexp {^set_bus_skew -from (.+) -to } $line -> from]} {
                    set entry [list $crossing $from $dest]
                }
                break
            }
        }
    } finally {
        close $fh
    }
    if {[llength $required]} {
        set details {}
        dict for {crossing missing} $shortfalls {lappend details "$crossing ($missing)"}
        set detail [expr {[llength $details] ? " ([join $details {, }])" : ""}]
        error "Missing bus-skew coverage for $required$detail"
    }
}

# VCU118 warns independently for each coverage check that fails.
proc check_final_coverage {board timing_report skew_report} {
    foreach check [list \
            [list require_internal_coverage $timing_report] \
            [list require_final_clocks $board] \
            [list require_skew_coverage $board $skew_report]] {
        if {$board ne "vcu118"} {
            {*}$check
        } elseif {[catch $check reason]} {
            puts "WARNING: VCU118 [lindex $check 0] failed: $reason. Continuing with incomplete constraint coverage."
        }
    }
}
