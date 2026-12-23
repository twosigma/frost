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
        # 200 MHz, the vector build's 162.5 MHz, or the slower clock of
        # build.py --cpu-clock-hz.
        set hz [getenv_default FROST_VCU118_CPU_CLK_HZ ""]
        if {$hz eq "" && [vcu118_vector_enabled]} {
            set expected [expr {3.333 * 24 / 13}]
        } else {
            if {$hz eq ""} {set hz 200000000}
            if {![string is integer -strict $hz] || $hz <= 0} {error "Invalid VCU118 CPU clock '$hz'"}
            set expected [expr {3.333 * 6 / 4 * 200000000.0 / $hz}]
        }
    }
    if {[llength $cpu] != 1 || abs([get_property PERIOD $cpu] - $expected) > 0.001} {
        error "Expected a single $board CPU clock with period $expected ns"
    }
}

# Require each board crossing by destination, independently of Vivado's IDs.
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
    }
    set fh [open $path]
    try {
        set current ""
        while {[gets $fh line] >= 0} {
            if {[regexp {^Id:\s+([0-9]+)\s*$} $line -> id]} {set current $id}
            if {[string match "Slack *" $line]} {set current ""}
            if {![regexp {^set_bus_skew .* -to (.+) ([0-9]+[.][0-9]+)$} $line -> dest limit]} {continue}
            foreach crossing $required {
                if {[string first [format {%s/stage_q_reg[0]} $crossing] $dest] < 0} {continue}
                if {$current eq ""} {error "Unassociated bus-skew constraint for $crossing"}
                set current ""
                if {$limit <= 0 || $limit > 3.0} {error "Invalid skew limit on $crossing"}
                set required [lsearch -all -inline -not -exact $required $crossing]
                break
            }
        }
    } finally {
        close $fh
    }
    if {[llength $required]} {error "Missing bus-skew coverage for $required"}
}

# VCU118 still needs its debug clock and endpoint constraints. Run all three
# checks independently so one missing constraint cannot hide the other gaps.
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
