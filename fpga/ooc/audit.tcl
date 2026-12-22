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

# Vivado can omit IS_C_INVERTED entirely on an inferred FDRE. Check the
# effective launch and capture edges on each measured path even in that case.
proc oq::samplerEdge {name edge inv detail} {
    if {$inv ne ""} {
        if {$inv in {1'b0 1'b1}} {set inv [string index $inv end]}
        if {![string is boolean -strict $inv] || !!$inv != ($edge eq "neg")} {
            error "edge $name IS_C_INVERTED=$inv"
        }
    }
    set expected [dict get {pos rise neg fall} $edge]
    if {![regexp {Requirement:\s+\S+\s+\(\S+ (rise|fall)@\S+ - \S+ (rise|fall)@} $detail -> to from] ||
        $from ne $expected || $to ne $expected} {error "edge $name timing path"}
}

# Amortize report generation over a bounded group. measure checks every
# destination. Match its exact launch separately, independent of report order.
proc oq::ioPaths {dir samples delayLog} {
    set src {}
    set dst {}
    set expected {}
    foreach sample $samples {
        lassign $sample p pin c clk edge inv
        if {$dir eq "input"} {
            lappend src $p
            lappend dst $pin
            dict set expected $pin [list $p $clk $edge $inv]
        } else {
            lappend src $c
            lappend dst $p
            dict set expected $p [list $c/C $clk $edge $inv]
        }
    }
    foreach mode {min max} {
        set paths [measure $dir $mode $src {} $dst]
        foreach path $paths {
            set end [get_property ENDPOINT_PIN $path]
            lassign [dict get $expected $end] start clk
            if {[get_property STARTPOINT_PIN $path] ne $start ||
                [get_property STARTPOINT_CLOCK $path] ne $clk ||
                [get_property ENDPOINT_CLOCK $path] ne $clk} {error "delay path $end"}
            set field [string toupper ${dir}_DELAY]
            if {[finite $end [get_property $field $path]] != 0} {error "nonzero $mode delay $end"}
        }
        set report [report_timing -of_objects $paths -return_string]
        puts $delayLog $report
        set pending $expected
        set sections [split [regsub -all -line {^Slack \(} $report "\x1e"] "\x1e"]
        foreach detail [lrange $sections 1 end] {
            if {![regexp {Source:\s+(\S+)} $detail -> from] ||
                ![regexp {Destination:\s+(\S+)} $detail -> to] ||
                ![dict exists $pending $to]} {error "unexpected $mode I/O report"}
            lassign [dict get $pending $to] start clk edge inv
            if {$from ne $start} {error "wrong launch $from for $to"}
            samplerEdge $to $edge $inv $detail
            set pat [format {%s (external )?delay\s+[-+]?0\.0+\s} $dir]
            if {![regexp -nocase $pat $detail]} {error "missing zero $mode delay $to"}
            dict unset pending $to
        }
        if {[dict size $pending]} {error "missing $mode reports [dict keys $pending]"}
    }
}

proc oq::ioCheck {h split clocks} {
    set exempt {i_clk}
    if {$h == 7} {
        lappend exempt i_dtm_bscan_tck i_nic_tx_clk i_nic_rx_clk i_free_clk
        if {$split} {lappend exempt i_cpu_clk}
        if {[dict get $::cfg dual]} {lappend exempt i_pcs_clk}
    }
    set used {}
    foreach c $exempt {
        set port [single $c [get_ports -quiet $c]]
        if {[get_property DIRECTION $port] ne "IN"} {error $c}
        lappend used $c
    }
    set delayLog [open io_delays.rpt w]
    set audit [open io_pins.tsv w]
    set rowsSeen {}
    set samples(input) {}
    set samples(output) {}
    foreach line [::rows $::root/ports] {
        lassign $line dir base clk edge
        if {[llength $line] != 4 || $base in $rowsSeen || $clk ni $clocks ||
            $dir ni {input output} || $edge ni {pos neg}} {error $line}
        lappend rowsSeen $base
        set re [format {^%s(\[[0-9]+\])*$} $base]
        set ps [need $line [get_ports -quiet -regexp $re]]
        foreach p $ps {
            set n [get_property NAME $p]
            if {$n in $used} {error "duplicate $n"}
            lappend used $n
            set nets [need $n [get_nets -quiet -segments -of_objects $p]]
            if {$dir eq "input"} {
                set portDir IN
                set term D
                set pins [get_pins -quiet -leaf -of_objects $nets -filter {DIRECTION == IN}]
            } else {
                set portDir OUT
                set term Q
                set pins [get_pins -quiet -leaf -of_objects $nets -filter {DIRECTION == OUT}]
            }
            if {[get_property DIRECTION $p] ne $portDir} {error "direction $p"}
            foreach pin [need $n $pins] {
                set c [single $pin [get_cells -of_objects $pin]]
                if {![string match FD* [get_property REF_NAME $c]] ||
                    [get_property REF_PIN_NAME $pin] ne $term ||
                    ![string match "${base}_q_reg*" [get_property NAME $c]]} {error "$n $pin"}
                seqClock $c $clk
                set inv [get_property IS_C_INVERTED $c]
                lappend samples($dir) [list $p $pin $c $clk $edge $inv]
                if {[llength $samples($dir)] == 256} {
                    ioPaths $dir $samples($dir) $delayLog
                    set samples($dir) {}
                }
                puts $audit [join [list $n $dir $clk $edge $pin $c] "\t"]
            }
        }
    }
    foreach dir {input output} {
        if {[llength $samples($dir)]} {ioPaths $dir $samples($dir) $delayLog}
    }
    close $audit
    close $delayLog
    same allPorts $used [names [get_ports]]
}

proc oq::checkClocks {spec} {
    same clocks [names [get_clocks]] [dict keys $spec]
    set f [open clocks.tsv w]
    dict for {clock definition} $spec {
        lassign $definition source expected
        set c [K $clock]
        set period [finite $clock [get_property PERIOD $c]]
        if {$expected eq "generated"} {
            set expected [expr {4*[get_property PERIOD [K sys]]}]
            if {[get_property MASTER_CLOCK $c] ne "sys"} {error "programming master"}
            set buffer [single divider [C prog_buf]]
            if {[get_property REF_NAME $buffer] ne "BUFGCE_DIV" ||
                [get_property BUFGCE_DIVIDE $buffer] != 4} {error "divider"}
            on [pin $buffer I] sys
            foreach enable {CE CLR} value {VCC GND} {
                set cell [single $enable [get_cells -of_objects [driver [pin $buffer $enable]]]]
                if {[get_property REF_NAME $cell] ne $value} {error "prog $enable"}
            }
            on [pin $buffer O] prog
        } else {
            # Keep the port collection typed through the connectivity queries.
            set port [countIs $source [get_ports -quiet $source] 1]
            same "source of $clock" [get_property SOURCE_PINS $c] [list $source]
            same "clock of $source" [names [get_clocks -quiet -of_objects $port]] [list $clock]
            set net [countIs "net of $source" [get_nets -quiet -of_objects $port] 1]
            same "clock net of $source" [names [get_clocks -quiet -of_objects $net]] [list $clock]
        }
        set waveform [countIs $clock [get_property WAVEFORM $c] 2]
        if {abs($period-$expected)>0.0006 || [lindex $waveform 0] != 0 ||
            abs([lindex $waveform 1]-$period/2)>0.0006} {error "clock $clock $period $waveform"}
        puts $f [join [list $clock $source $period $waveform] "\t"]
    }
    close $f
}

proc oq::snapshot {cfg spec} {
    set h [dict get $cfg h]
    # NAME identifies the in-memory design or checkpoint, not the RTL top.
    set top [get_property TOP [current_design]]
    set part [get_property PART [current_design]]
    if {$top ne [dict get $cfg top] || $part ne "xcux35-vsva1365-3-e"} {
        error "design identity top='$top' part='$part'"
    }
    if {[llength [get_cells -quiet -hierarchical -filter {IS_BLACKBOX == 1}]]} {
        error "unresolved logic"
    }
    update_timing
    checkClocks $spec
    if {$h == 7} {boundary $cfg 0}
    ioCheck $h [dict get $cfg split] [dict keys $spec]
    write_xdc -force effective.xdc
    report_timing_summary -delay_type min_max -check_timing_verbose \
        -report_unconstrained -max_paths 20 -file timing.rpt
    check_timing -verbose -file coverage.rpt
    report_clocks -file clocks.rpt
    foreach mode {setup hold} {report_clock_interaction -$mode -file interaction.$mode.rpt}
    report_exceptions -file exceptions.rpt
    report_exceptions -ignored -file ignored.rpt
    report_exceptions -coverage -file exception_coverage.rpt
    report_utilization -file util.rpt
    report_utilization -hierarchical -hierarchical_depth 20 -file hierarchy.rpt
    report_control_sets -verbose -file controls.rpt
    report_high_fanout_nets -file fanout.rpt
    report_drc -file drc.rpt
    report_methodology -file methodology.rpt
    foreach kind {max min} {
        report_timing -delay_type $kind -max_paths 10 -nworst 1 -input_pins -file $kind.rpt
    }
    if {$h == 7} {
        report_cdc -details -file cdc.rpt
        report_bus_skew -file skew.rpt
        auditSkew
    }
    set summary [::get_setup_timing_summary timing.rpt]
    set f [open summary.tsv w]
    foreach analysis {setup hold pulse} fields {{wns tns failing total} {whs ths hf he} {wpws tpws pf pe}} {
        foreach metric {worst sum failing total} key $fields {
            puts $f "${analysis}_$metric\t[dict get $summary $key]"
        }
    }
    close $f
    ::require_internal_coverage timing.rpt
    set raw [join [::rows timing.rpt] "\n"]
    foreach k {no_input_delay no_output_delay} {
        set pat [format {^[ \t]*[0-9]+\. checking %s \(([0-9]+)\)[ \t]*$} $k]
        foreach {heading n} [need $k [regexp -all -inline -line $pat $raw]] {
            if {$n != 0} {error $heading}
        }
    }
}
proc oq::verify {h split clocks keys width misses beat trap} {
    begin [expr {$split ? "core" : "sys"}]
    geometry
    set cluster ""
    set hart ""
    set client ""
    switch -- $h {
        1 {fetch "" $keys $trap}
        2 {set cpu cpu_inst}
        3 {set hart hart}
        4 {set hart cpu/hart; set cluster cpu/cluster_memory}
        5 {
            set cpu cpu_inst
            set client line_client
            set cluster cluster_memory
            set rst [reg rst_line_q]
            q reset.lineInput [reg i_rst_q] [pin $rst D]
            q reset.lineLoads $rst [M reset.lineClientLoads]
            q fatal.cpu [reg i_fatal_stop_q] [M fatal.cpuLoads]
            q fatal.client [reg i_fatal_stop_q] [M fatal.clientLoads]
            q fatal.cluster [reg i_cm_fatal_error_q] [M fatal.clusterLoads]
        }
        6 {set v u_vec_unit}
        7 {set hart platform/cpu/hart; set cluster platform/cpu/cluster_memory}
        default {error $h}
    }
    if {$hart ne ""} {
        set cpu $hart/cpu_inst
        set client [format {%s/gen_line_client[./]line_client} $hart]
        fetch $hart/ $keys 0
        cache $hart $misses $beat
        route fatal.stop
        if {$h == 3} {route fatal.feedbackCut} else {route fatal.feedback}
    }
    if {$h in {2 3 4 5 7}} {
        frontEnd $cpu
        dispatch $cpu
        memory $cpu [expr {$hart ne ""}]
        set v [format {%s/gen_vector_unit[./]u_vec_unit} $cpu]
        route fetch.cpuTranslation fetch.cpuActive fetch.cpuSplit fetch.cpuCapture
        if {$keys == 2} {route fetch.cpuSavedData fetch.cpuSavedKey fetch.cpuSavedUse}
    }
    if {$h in {2 3 4 5 7}} {vectorMemory $cpu $client $cluster}
    if {$cluster ne ""} {home $cluster}
    if {$h != 1} {
        vrf $v $width
        execute $v $width
    }
    if {$h == 4} {route reset.next reset.leaf reset.axi}
    if {$h == 7} {
        bus $split
        releases $split
        route reset.nextUse reset.soc reset.cpu reset.axi reset.debugUse reset.firstPacket
        if {[dict get $::cfg has_reset_hold] && $split} {
            route reset.holdObserve reset.holdReqSync reset.holdAck reset.fabricHoldObserve \
                reset.fabricHoldReqSync reset.fabricHoldAck
        }
        if {[dict get $::cfg por]} {route reset.powerAssertion reset.powerRelease}
    }
    # Evaluate the entire approved route table including additional discovered
    # alternatives and the successor keys named in history.tsv.
    foreach key [dict keys $::oq::routes] {
        if {![dict exists $::oq::used $key.0]} {route $key}
    }
    end
    partition $h $clocks
}

proc oq::resourceTable {} {
    variable bindings
    set report [open resources.tsv w]
    set scopes [need "resource groups" [dict keys $bindings area.*]]
    if {"area.glue" ni $scopes} {error "glue scope"}
    set assigned {}
    foreach scope [linsert [lsort $scopes] 0 whole] {
        if {$scope eq "whole"} {
            set path util.rpt
            set label whole
        } else {
            if {![regexp {^area\.([a-zA-Z0-9_]+)$} $scope -> label] || $label eq "whole"} {error $scope}
            set path $scope.rpt
            set cells [M $scope]
            foreach cell [names $cells] {
                if {[dict exists $assigned $cell]} {error "overlap $cell"}
                dict set assigned $cell 1
            }
            report_utilization -cells $cells -file $path
        }
        set fields {}
        foreach line [::rows $path] {
            if {[regexp {^\|\s*([^|]+)\|\s*([0-9.]+)\s*\|} $line -> key value]} {
                dict set fields [string trimright [string trim $key] *] $value
            }
        }
        set values [list $label]
        foreach name {{CLB LUTs} {Register as Flip Flop} {CLB Registers} {Unique Control Sets}
                      RAMB18 RAMB36/FIFO {Block RAM Tile} URAM DSPs} {
            lappend values [finite $name [dict get $fields $name]]
        }
        puts $report [join $values "\t"]
    }
    close $report
}

proc oq::geometry {} {
    set f [open checks.tsv w]
    set seen {}
    foreach row [need geometry [::rows geometry.tsv]] {
        lassign [countIs property [split $row "\t"] 4] key object field expected
        if {$key in $seen || ![regexp {^[A-Z0-9_.]+$} $field]} {error $row}
        lappend seen $key
        set value [get_property $field [single $key [M $object]]]
        puts $f [join [list $key $expected $value] "\t"]
        if {$value ne $expected} {error "EFFECTIVE_OWNER_MISMATCH $key $expected $value"}
    }
    close $f
    resourceTable
}
