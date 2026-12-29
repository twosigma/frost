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


# Model the final checkpoint queries for both board configurations.
cd $::env(WORK)
proc exit {args} {}
rename source original_source
proc source {path} {
    # DDR isolation and NIC recovery have dedicated tests in test_fpga_build.py;
    # stub them here and record that the final step invokes both.
    switch -- [file tail $path] {
        ddr_isolation.tcl {
            namespace eval frost_ddr {
                proc check {board stage} {
                    if {$board ne $::env(MODEL_BOARD) || $stage ne "final"} {
                        error "Unexpected DDR isolation check: $board $stage"
                    }
                    puts "CHECK frost_ddr $board $stage"
                }
            }
            return
        }
        nic_recovery.tcl {
            namespace eval frost_nic {
                proc check {board stage} {
                    if {$board ne $::env(MODEL_BOARD) || $stage ne "final"} {
                        error "Unexpected NIC recovery check: $board $stage"
                    }
                    puts "CHECK frost_nic $board $stage"
                }
            }
            return
        }
    }
    uplevel 1 [list original_source $path]
}
proc unknown {cmd args} {
    switch -- $cmd {
        open_checkpoint {return {}}
        current_design - current_fileset {return design}
        get_cells {
            # The VCU118 skew check looks up a Gray bus by pin or by cell name.
            set named [lindex $args end]
            if {![string match */u_cdc/* $named]} {return {scan0 scan1}}
            if {[lindex $args 0] ne "-of_objects"} {return $named}
            return [lmap pin $named {file dirname $pin}]
        }
        get_pins {
            if {[regexp {^NAME =~ "\*(\S+)/stage_q_reg\[0\]\[\*\]\*/D"$} \
                    [string trim [lindex $args end]] -> crossing]} {
                return [list "$crossing/stage_q_reg\[0\]\[0\]/D"]
            }
            if {[lindex $args 0] eq "-leaf" && [string match */u_cdc/* $args]} {
                return [string map {{stage_q_reg[0][0]/D} {gray_reg[0]/Q}} [lindex $args end]]
            }
            if {[lindex $args end] eq "u_clock_gen/u_mmcm/CLKOUT0"} {
                if {$args ne {-quiet u_clock_gen/u_mmcm/CLKOUT0}} {error "Expected a quiet pin query"}
                if {$::env(CASE) eq "missing_clock_pin"} {return {}}
                return clkout
            }
            if {[lsearch -exact $args -of_objects] >= 0} {return {tck0 tck1}}
            if {[string match *req_seen* $args]} {return receiver}
            return reg
        }
        get_clocks {
            if {[lindex $args end] eq "clkout"} {return cpu}
            if {[lindex $args end] eq "receiver" && $::env(CASE) ne "wrong_receiver"} {return cpu}
            if {$::env(CASE) eq "missing_dtm_clock" && [lindex $args end] eq "reg"} {return {}}
            if {[lindex $args end] eq "tck1"} {
                if {$::env(CASE) eq "missing_tck"} {return {}}
                if {$::env(CASE) eq "other_tck"} {return other_tck}
            }
            return [expr {[lindex $args end] eq "clock_from_mmcm" ? "cpu" : "tck"}]
        }
        get_property {
            switch [lindex $args 0] {
                PART {return [expr {$::env(CASE) eq "wrong_part" ? "other" : $::env(MODEL_PART)}]}
                TOP {
                    if {$::env(CASE) eq "top_fallback"} {return ""}
                    return [expr {$::env(CASE) eq "wrong_top" ? "other" : "$::env(MODEL_BOARD)_frost"}]
                }
                PERIOD {
                    if {[lindex $args 1] in {tck other_tck}} {return $::env(MODEL_TCK_PERIOD)}
                    return $::env(MODEL_PERIOD)
                }
            }
            return 0
        }
        get_timing_paths {
            if {[dict get $args -nworst] != 1} {error "Expected one path per endpoint"}
            return {path}
        }
        get_nets {
            # Each modeled crossing pin stands for its own net.
            return [expr {[string match */u_cdc/* $args] ? [lindex $args end] : {}}]
        }
        list_property - get_ports {return {}}
        get_debug_cores {
            switch -- $::env(CASE) {
                debug_probes {set cores {dbg_hub u_ila_fetch}}
                missing_fetch_core {set cores {dbg_hub jtag_to_axi_bridge}}
                default {set cores {}}
            }
            if {$args eq {-quiet}} {return $cores}
            return [lsearch -all -inline -exact $cores [lindex $args end]]
        }
        report_route_status {
            set fh [open [lindex $args end] w]
            puts $fh "# of nets with routing errors... : 0\n# of routable nets... : 1"
            puts $fh "# of fully routed nets... : [expr {$::env(CASE) ne "unrouted"}]"
            close $fh
        }
        report_bus_skew {file copy -force $::env(SKEW) [lindex $args end]}
        report_timing_summary {
            set fh [open [lindex $args end] w]
            puts $fh "WNS(ns) TNS(ns) TNS Failing Endpoints TNS Total Endpoints"
            puts $fh "------- ------- --------------------- -------------------"
            set row {-0.000 0.000 0 100 0.0 0.0 0 100 0.0 0.0 0 100}
            foreach {case index} {setup 2 hold 6 pulse 10} {
                if {$::env(CASE) eq $case} {lset row $index 1}
            }
            if {$::env(CASE) eq "mismatch"} {lset row 2 2}
            if {$::env(CASE) ne "truncated"} {puts $fh $row}
            foreach check {no_clock constant_clock pulse_width_clock unconstrained_internal_endpoints
                           multiple_clock generated_clocks loops partial_input_delay partial_output_delay latch_loops} {
                set count [expr {$check eq $::env(CASE)}]
                if {$::env(CASE) eq "coverage_gaps"} {
                    switch -- $check {
                        no_clock {set count 2}
                        unconstrained_internal_endpoints {set count 3}
                        latch_loops {continue}
                    }
                }
                set heading "1. checking $check ($count)"
                puts $fh $heading
                if {$::env(CASE) eq "coverage_gaps" && $count > 0} {puts $fh $heading}
            }
            close $fh
        }
        report_utilization - report_high_fanout_nets - report_drc - write_debug_probes - write_bitstream {
            if {$args eq "-return_string"} {return "| Design : $::env(MODEL_BOARD)_frost"}
            close [open [lindex $args end] w]
        }
        default {error "Unexpected command $cmd $args"}
    }
}
set argv [list $::env(MODEL_BOARD) bitstream Default input.dcp 0]
set argc [llength $argv]
set failed [catch {source $::env(BUILD)} result]
puts "RESULT failed=$failed image=[file exists $::env(MODEL_BOARD)_frost.bit] reason=$result"
