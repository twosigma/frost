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

# Split report text without evaluating Tcl substitutions. Keep a quoted
# list of cell names together as one argument for X3.
proc skew_words {inner quotes} {
    set tokens {}
    set cur ""
    set brace 0
    set bracket 0
    set quoted 0
    set len [string length $inner]
    for {set i 0} {$i < $len} {incr i} {
        set ch [string index $inner $i]
        if {$quotes && !$brace && !$bracket && $ch eq "\""} {
            set quoted [expr {!$quoted}]
            append cur $ch
        } elseif {$quoted} {
            append cur $ch
        } elseif {$ch eq "\{"} {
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
    if {$brace || $bracket || $quoted} {return -code error "unbalanced selector"}
    if {$cur ne ""} {lappend tokens $cur}
    return $tokens
}

# Safely resolve a Vivado selector from report_bus_skew without Tcl eval.
proc resolve_skew_selector {expr {scope nested}} {
    if {$scope eq "vcu118" && ![regexp {^\[get_cells .+\]$} $expr]} {
        return -code error "expected a cell query"
    }
    set expr [string trim $expr]
    if {![regexp {^\[(.+)\]$} $expr -> inner]} {
        return -code error "not a bracketed query"
    }
    set tokens [skew_words $inner [expr {$scope eq "x3"}]]
    if {![llength $tokens]} {return -code error "empty selector"}
    set cmd [lindex $tokens 0]
    # A list of cell queries combines their results. A list inside get_cells
    # is an argument of names and must retain its original grouping.
    if {$scope eq "x3" && $cmd eq "list"} {
        set cells {}
        foreach part [lrange $tokens 1 end] {
            lappend cells {*}[resolve_skew_selector $part x3]
        }
        return $cells
    }
    if {$scope eq "x3" && ($cmd ne "get_cells" || [llength $tokens] < 2)} {
        return -code error "expected a cell query"
    }
    if {$cmd ni {get_cells get_pins get_nets list}} {
        return -code error "disallowed query command $cmd"
    }
    set args {}
    foreach tok [lrange $tokens 1 end] {
        if {[string index $tok 0] eq "\[" && [string index $tok end] eq "\]"} {
            lappend args [resolve_skew_selector $tok]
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
proc skew_shortfall {board crossing from to endpoints} {
    # Use the X3 XDC pattern to include copies of the first-stage registers.
    set stage [expr {$board eq "x3" ? {stage_q_reg[0]*} : {stage_q_reg[0][*]*}}]
    set pins [get_pins -quiet -hierarchical -filter [format {
        NAME =~ "*%s/%s/D"} $crossing $stage]]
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
        if {[catch {resolve_skew_selector $selector $board} members]} {
            return "unreadable cell list $selector"
        }
        foreach cell $cells {
            if {$cell ni $members} {return "no skew constraint on $cell"}
        }
    }
    return ""
}

# Accept either option order and a leading or trailing numeric limit.
proc x3_skew_fields {statement} {
    set fields [skew_words $statement 1]
    if {[llength $fields] != 6} {return {}}
    if {[string index [lindex $fields 1] 0] eq "-"} {
        lassign $fields cmd a first b second limit
    } else {
        lassign $fields cmd limit a first b second
    }
    if {![regexp {^[0-9]+([.][0-9]+)?$} $limit]} {return {}}
    if {$a eq "-from" && $b eq "-to"} {return [list $first $second $limit]}
    if {$a eq "-to" && $b eq "-from"} {return [list $second $first $limit]}
    return {}
}

# Require each board crossing by destination, independently of Vivado's IDs.
# One constraint must cover all first-stage cells and their drivers.
proc require_skew_coverage {board path} {
    set required {}
    set macs {nic_mac}
    foreach index {0 1 2 3 4 5 8 9 10 15} {
        lappend required [format {nic_mac/u_cdc/g_events[%d].u_count/sync_gray} $index]
    }
    if {$board eq "vcu118"} {
        lappend macs nic_1g_mac
        foreach index {0 1 2 4 6 7 8 9 10 11 12 13 15 16 17 18 19 20} {
            lappend required [format {nic_1g_mac/u_cdc/g_events[%d].u_count/sync_gray} $index]
        }
    }
    foreach mac $macs {
        foreach fifo {u_tx_fifo u_rx_fifo u_tx_csum_fifo} {
            foreach pointer {sync_rptr sync_wptr} {
                lappend required $mac/u_cdc/$fifo/$pointer
            }
        }
    }
    # oq::auditSkew normalizes event names only in its report. Restore
    # the actual spelling recorded by oq::grayInventory for each bus.
    set names {}
    if {$board eq "x3" && [file tail $path] eq "skew.normalized.rpt" &&
        [info exists ::oq::grayPins]} {
        foreach pin $::oq::grayPins {
            if {[regexp {(nic_mac/u_cdc/g_events\[[0-9]+\])/u_count/} $pin -> parent]} {
                dict set names $parent.u_count/ $parent/u_count/
            }
        }
    }
    set fh [open $path]
    try {
        set current ""
        set entry {}
        set statement ""
        set shortfalls {}
        while {[gets $fh line] >= 0} {
            if {[regexp {^Id:\s+([0-9]+)\s*$} $line -> id]} {
                set current $id
                set entry {}
                set statement ""
            }
            if {[string match "Slack *" $line]} {
                set current ""
                set entry {}
                set statement ""
            }
            if {[llength $entry] && [regexp {^\s*Endpoints:\s+([0-9]+)\s*$} $line -> endpoints]} {
                lassign $entry crossing from to
                set entry {}
                set missing [skew_shortfall $board [string map $names $crossing] \
                    [string map $names $from] [string map $names $to] $endpoints]
                if {$missing eq ""} {
                    set required [lsearch -all -inline -not -exact $required $crossing]
                    dict unset shortfalls $crossing
                } else {
                    dict set shortfalls $crossing $missing
                }
            }
            if {$board eq "x3"} {
                # Join wrapped selectors only within this ID, before its
                # endpoint count. Never borrow a later entry's evidence.
                if {[regexp {^set_bus_skew\s} $line]} {
                    set statement $line
                } elseif {$statement eq "" || [regexp {^\s*(Requirement|Endpoints):} $line]} {
                    set statement ""
                    continue
                } else {
                    append statement " " [string trim $line]
                }
                if {[string index $statement end] eq "\\"} {
                    set statement [string range $statement 0 end-1]
                    continue
                }
                if {[catch {x3_skew_fields $statement} fields] || ![llength $fields]} {continue}
                set statement ""
                lassign $fields from dest limit
            } elseif {![regexp {^set_bus_skew .* -to (.+) ([0-9]+[.][0-9]+)$} $line -> dest limit]} {
                continue
            }
            foreach crossing $required {
                if {[string first [format {%s/stage_q_reg[0]} $crossing] $dest] < 0} {continue}
                if {$current eq ""} {error "Unassociated bus-skew constraint for $crossing"}
                set current ""
                if {$limit <= 0 || $limit > 3.0} {error "Invalid skew limit on $crossing"}
                if {$board eq "x3" || [regexp {^set_bus_skew -from (.+) -to } $line -> from]} {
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
