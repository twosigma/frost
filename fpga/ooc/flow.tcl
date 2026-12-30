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

# The caller supplies an independently approved manifest digest as the sole argument.
proc rows {path} {
    set ch [open $path r]
    try {set text [read $ch]} finally {close $ch}
    if {$text eq ""} {return {}}
    if {[string index $text end] ne "\n"} {error "unterminated record $path"}
    return [lrange [split $text "\n"] 0 end-1]
}

proc clock_spec {cfg} {
    set period [dict get {1 3.103030303 2 6.206060606} [dict get $cfg div]]
    set spec [dict create sys [list i_clk $period]]
    if {[dict get $cfg h] == 7} {
        dict set spec prog {prog_buf/O generated}
        dict set spec tck {i_dtm_bscan_tck 50.000}
        dict set spec tx {i_nic_tx_clk 6.206060606}
        dict set spec rx {i_nic_rx_clk 6.206060606}
        dict set spec free {i_free_clk 6.666666667}
        if {[dict get $cfg split]} {dict set spec core [list i_cpu_clk $period]}
        if {[dict get $cfg dual]} {dict set spec pcs {i_pcs_clk 8.000}}
    }
    return $spec
}

# The h6 floating-point options, as in variants.py: each macro an option defines
# and the option values that define it as 1.
set fp_options {
    rolling {FROST_VEC_FP_ROLLING 1}
    dot_pair {FROST_DOT_FP_PAIR 1}
    bf16 {FROST_ZFBFMIN 2 FROST_VECTOR_ZVFBFMIN {1 2} FROST_VECTOR_ZVFBFWMA 2}
    bf16_rolling {FROST_VECTOR_BF16_ROLLING 1}
}

set matrix_options {
    zvvm_state {FROST_VECTOR_ZVVM_STATE 1}
    zvvm_tile {FROST_VECTOR_ZVVM_TILE 1}
    zvvm_int {FROST_VECTOR_ZVVM_INT 1}
    zvvm_bf16 {FROST_VECTOR_ZVVM_BF16 1}
}

# List the macro definitions that the case's options call for.
proc option_defines {cfg} {
    set result {}
    dict for {option macros} [dict merge $::fp_options $::matrix_options] {
        if {![dict exists $cfg $option]} {continue}
        foreach {macro on} $macros {
            lappend result $macro=[expr {[dict get $cfg $option] in $on}]
        }
    }
    return $result
}

proc validate_case_projection {fields approval} {
    if {[llength $fields] != 8} {error "settings length"}
    lassign $fields fmt h top split dual por div has_reset_hold
    if {$fmt ne "2" || $h ni {1 2 3 4 5 6 7 8 9} || $div ni {1 2}} {error "case header"}
    set tops {1 h1_fetch 2 h2_dispatch 3 h3_memory 4 h4_cache 5 h5_vector_memory 6 h6_vector_execute
        7 h7_bus 8 h8_fetch_pc 9 h9_l1d}
    if {$top ne [dict get $tops $h]} {error "top"}
    foreach b [list $split $dual $por $has_reset_hold] {
        if {$b ni {0 1}} {error "non-binary setting"}
    }
    if {$h != 7 && ($split || $dual || $por)} {error "h7 branch on other top"}
    set actions [rows action]
    if {[llength $actions] != 1 || [lindex $actions 0] ni {discover verify}} {error "action"}
    if {![regexp {^[0-9a-f]{64}$} $approval]} {error "approval digest"}
    # Compare every scalar, script, staged byte, port and selected define with
    # the typed manifest. Nothing from a data file is evaluated as Tcl.
    exec python3 -B fpga/ooc/views.py inventory --out [pwd] --approved $approval
    set cfg [dict create action [lindex $actions 0] top $top]
    foreach line [rows variant] {
        if {![regexp {^([a-z][a-z0-9_]*) ([0-9a-z.]+)$} $line -> k v] ||
            [dict exists $cfg $k]} {error $line}
        dict set cfg $k $v
    }
    foreach k {h split dual por div has_reset_hold} {
        if {[dict get $cfg $k] ne [set $k]} {error "inconsistent $k"}
    }
    foreach flag {OOC_SPLIT_CPU OOC_DUAL_NIC OOC_POR} bit [list $split $dual $por] {
        if {[llength [lsearch -all -exact [rows defines] $flag]] != $bit} {error $flag}
    }
    # Only a requested option may define one of these macros.
    set options [lsearch -all -inline -regexp [rows defines] {^FROST_(VEC_|DOT_|ZF|VECTOR_)}]
    if {[lsort $options] ne [lsort [option_defines $cfg]]} {error "floating-point options"}
    foreach key [dict keys $::fp_options] {
        if {$h != 6 && [dict exists $cfg $key]} {error "h6 option on other top"}
    }
    foreach key [dict keys $::matrix_options] {
        if {![dict exists $cfg $key]} {continue}
        set value [dict get $cfg $key]
        if {$h < 2 || $h > 7 || $value ni {0 1}} {error "unsupported $key"}
    }
    set rvy [expr {[dict exists $cfg rvy] ? [dict get $cfg rvy] : 0}]
    if {$rvy ni {0 1 2}} {error "unsupported rvy"}
    set defs [rows defines]
    set want_rvy [expr {$rvy in {1 2}}]
    set want_hybrid [expr {$rvy == 2}]
    if {[llength [lsearch -all -regexp $defs {^FROST_RVY(=|$)}]] != $want_rvy ||
        ($want_rvy && [lsearch -exact $defs FROST_RVY=1] < 0)} {
        error "rvy option"
    }
    if {[llength [lsearch -all -regexp $defs {^FROST_RVY_HYBRID(=|$)}]] != $want_hybrid ||
        ($want_hybrid && [lsearch -exact $defs FROST_RVY_HYBRID=1] < 0)} {
        error "rvy option"
    }
    if {[llength [lsearch -all -exact $defs OOC_RVY]] !=
        ($want_rvy && $h in {1 2 3 4 5 7 8 9})} {error "OOC_RVY"}
    if {[llength [lsearch -all -exact $defs OOC_RVY_HYBRID]] !=
        ($want_hybrid && $h in {6 8})} {error "OOC_RVY_HYBRID"}
    return $cfg
}

proc main {approval} {
    global cfg spec root
    set root [pwd]
    set cfg [validate_case_projection [rows settings] $approval]
    set spec [clock_spec $cfg]
    if {![regexp {^2025\.2($|[ .])} [version -short]] ||
        ![regexp {SW Build 6299465\M} [version]]} {error "Vivado build"}
    set f [open version.txt w]
    puts $f [version]
    close $f
    close [open STARTED {WRONLY CREAT EXCL}]
    set threads [expr {[dict exists $cfg threads] ? [dict get $cfg threads] : 2}]
    set_param general.maxThreads $threads
    foreach script {timing_checks scan queries boundary gray levels reset bus fetch dispatch
                    memory cache vector_memory vrf execute partition audit} {
        uplevel #0 [list source $script.tcl]
    }
    if {[dict get $cfg action] eq "discover"} {
        foreach id {8-11241 8-6901 8-605 8-324} {
            set_msg_config -id "\[Synth $id\]" -new_severity ERROR
        }
        set part xcux35-vsva1365-3-e
        create_project -in_memory -part $part
        set defs [rows defines]
        if {[llength [rows incdirs]]} {set_property include_dirs [rows incdirs] [current_fileset]}
        set_property verilog_define $defs [current_fileset]
        if {[lsort [get_property verilog_define [current_fileset]]] ne [lsort $defs]} {
            error "actual defines"
        }
        read_verilog -sv [rows sources]
        if {[dict get $cfg h] == 7} {
            set log [open memory.tsv {WRONLY CREAT EXCL}]
            foreach m [rows images] {
                set path [file normalize $m]
                read_mem $path
                set opened [get_files -quiet $path]
                if {[llength $opened]!=1 || [file normalize [get_property NAME $opened]] ne $path} {
                    error "memory file $path"
                }
                puts $log [join [list $m $path [lindex [exec sha256sum $path] 0]] "\t"]
            }
            close $log
        }
        source clock.tcl
        set a [list -mode out_of_context -top [dict get $cfg top] -part $part \
            -flatten_hierarchy rebuilt -directive AlternateRoutability]
        foreach kv [rows generics] {lappend a -generic $kv}
        synth_design {*}$a
    }
    uplevel #0 {source run.tcl}
}

if {[file tail [info script]] eq [file tail $argv0] || [llength [info commands version]]} {
    if {[catch {main {*}$argv} reason info]} {
        puts stderr [dict get $info -errorinfo]
        exit 1
    }
    exit 0
}
