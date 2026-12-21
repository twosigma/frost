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

# Read-only query of how the fetch translation key reaches the fetch PC.
#
# On a checkpoint of the fetch view (h8) or of the full design:
#   vivado -mode batch -source fpga/ooc/fetch_pc_paths.tcl \
#       -tclargs <design.dcp> [report.txt]
# Run that way without a .dcp first argument, it fails.
# With a design already open:
#   source fpga/ooc/fetch_pc_paths.tcl
#   puts [join [fetch_pc_paths::report] \n]
#
# For the PC register and the registers loaded beside it, the report says how
# many D pins have u_immu/key_va_q[14:12] in their fanin, gives the worst path
# from those bits (logic levels, data path delay, slack, path cells by block),
# and gives the worst path to the same pins from any startpoint. It only reads
# the design; the sole file it writes is the report, which must not exist yet.

namespace eval fetch_pc_paths {
    # Synthesis may add replica suffixes to a flip-flop's name.
    variable replica {(_rep(__[0-9]+)?)?$}
    variable key {(^|/)u_immu/key_va_q_reg\[1[2-4]\]}
    variable sinks {
        pc_q {(^|/)pc_controller_inst/pc_q_reg\[[0-9]+\]}
        pc_even_btb_idx_q {(^|/)pc_controller_inst/pc_even_btb_idx_q_reg\[[0-9]+\]}
        pc_even_dir_idx_q {(^|/)pc_controller_inst/pc_even_dir_idx_q_reg\[[0-9]+\]}
        o_realign_allowed {(^|/)pc_controller_inst/o_realign_allowed_reg}
    }
    # Instances that path cells are counted under.
    variable blocks {u_immu uncached_fetch cached_fetch u_fetch_owner pc_controller_inst}
}

# Flip-flops whose names match the anchored pattern, replicas included.
proc fetch_pc_paths::flops {pattern} {
    variable replica
    if {![regexp {([a-z0-9_]+)_reg} $pattern stem]} {error "pattern $pattern"}
    set filter "IS_PRIMITIVE == 1 && REF_NAME =~ FD* && NAME =~ *$stem*"
    set found {}
    foreach cell [get_cells -quiet -hierarchical -filter $filter] {
        if {[regexp -- "$pattern$replica" [get_property NAME $cell]]} {lappend found $cell}
    }
    return $found
}

# One line per timing path: levels, delay, slack, endpoints and cells by block.
proc fetch_pc_paths::describe {path} {
    variable blocks
    if {![llength $path]} {return "no constrained path"}
    set counts {}
    foreach cell [get_cells -quiet -of_objects $path] {
        set name [get_property NAME $cell]
        set block other
        foreach candidate $blocks {
            if {[regexp -- "(^|/)$candidate/" $name]} {set block $candidate; break}
        }
        dict incr counts $block
    }
    set census {}
    foreach block [concat $blocks other] {
        if {[dict exists $counts $block]} {lappend census $block=[dict get $counts $block]}
    }
    return [format "levels %s, delay %s, slack %s, %s -> %s, cells %s" \
        [get_property LOGIC_LEVELS $path] [get_property DATAPATH_DELAY $path] \
        [get_property SLACK $path] [get_property STARTPOINT_PIN $path] \
        [get_property ENDPOINT_PIN $path] [join $census " "]]
}

proc fetch_pc_paths::report {} {
    variable key
    variable sinks
    set keys [flops $key]
    if {![llength $keys]} {error "no u_immu/key_va_q\[14:12\] flip-flops in this design"}
    set from [lmap cell $keys {get_property NAME $cell}]
    set lines [list "key_va_q\[14:12\] flip-flops: [llength $keys]"]
    set details {}
    foreach {label pattern} $sinks {
        set cells [flops $pattern]
        if {![llength $cells]} {
            lappend lines "$label: no flip-flops"
            continue
        }
        set ends [get_pins -quiet -of_objects $cells -filter {REF_PIN_NAME == D}]
        set reached 0
        foreach end $ends {
            foreach start [all_fanin -flat -startpoints_only -to $end] {
                # A startpoint is a flip-flop pin or an input port.
                if {[regsub {/[^/]+$} [get_property NAME $start] {}] in $from} {
                    incr reached
                    break
                }
            }
        }
        lappend lines "$label: $reached of [llength $ends] D pins have the key in their fanin"
        if {$reached} {
            set path [get_timing_paths -quiet -delay_type max -from $keys -to $ends -max_paths 1]
            lappend lines "  from the key: [describe $path]"
            if {[llength $path]} {
                lappend details "== $label from the key ==" \
                    [report_timing -of_objects $path -input_pins -return_string]
            }
        }
        set path [get_timing_paths -quiet -delay_type max -to $ends -max_paths 1]
        lappend lines "  from anywhere: [describe $path]"
    }
    return [concat $lines $details]
}

proc fetch_pc_paths::main {checkpoint {out ""}} {
    open_checkpoint $checkpoint
    set text [join [report] \n]
    if {$out ne ""} {
        set f [open $out {WRONLY CREAT EXCL}]
        puts $f $text
        close $f
    }
    puts $text
}

# The report runs by itself only when Vivado is started in batch mode with this
# file as the script. That run needs a .dcp first argument: without one it fails
# rather than exiting with no report. In a Tcl or GUI session, or when another
# script sources this one, it only defines the procedures, whatever argv holds.
# In batch mode Vivado sets argv0 to the script it was started with.
if {[info exists ::rdi::mode] && $::rdi::mode eq "batch" && [info exists ::argv0] &&
    [file normalize [info script]] eq [file normalize $::argv0]} {
    if {![info exists ::argv] || ![string match *.dcp [lindex $::argv 0]]} {
        error "fetch_pc_paths.tcl needs -tclargs <design.dcp> \[report.txt\] in\
            batch mode, got \"[expr {[info exists ::argv] ? $::argv : {}}]\""
    }
    fetch_pc_paths::main {*}$::argv
}
