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

namespace eval oq {
    variable soc platform/soc
    variable master platform/cpu/cluster_memory/memory_fabric/master
    variable install
    variable cpuLimit
    variable grayLog
    variable grayPins
    variable grayCount
}
proc oq::seqClock {c clk} {
    on [countIs "clock pins" [pin $c C] [llength $c]] $clk
}
proc oq::asyncFF {c clk} {
    seqClock $c $clk
    foreach f $c {
        if {![string is true -strict [get_property ASYNC_REG $f]]} {error "ASYNC_REG $f"}
    }
}
proc oq::driver {p} {
    set nets [need "segments $p" [get_nets -quiet -segments -of_objects $p]]
    return [single "leaf driver $p" [get_pins -quiet -leaf -of_objects $nets \
        -filter {DIRECTION == OUT}]]
}
proc oq::direct {src d} {
    set drv [driver $d]
    if {[get_property REF_PIN_NAME $drv] ne "Q" ||
        [names [get_cells -of_objects $drv]] ne [names $src]} {error "driver $drv to $d"}
}
proc oq::timed {id src dst a b limit} {
    set p [single $id [get_timing_paths -setup -nworst 1 -max_paths 2 \
        -no_report_unconstrained -from $src -to $dst]]
    if {[get_property STARTPOINT_CLOCK $p] ne $a ||
        [get_property ENDPOINT_CLOCK $p] ne $b ||
        ![string is double -strict [get_property SLACK $p]]} {error "$id untimed or wrong domain"}
    finite $id [get_property SLACK $p]
    finite $id [get_property REQUIREMENT $p]
    if {$a eq $b} {measure $id.local min $src {} $dst}
    if {$limit ne "-" && abs([get_property REQUIREMENT $p]-$limit) > 0.0006} {
        error "$id ineffective delay"
    }
    return $p
}
proc oq::limit {src dst lim} {
    variable install
    variable rules
    lappend rules [list max [names $src] [names $dst] $lim]
    if {$install} {set_max_delay -datapath_only $lim -from $src -to $dst}
}
proc oq::holdCut {a b} {
    variable install
    variable rules
    lappend rules [list hold $a $b] [list hold $b $a]
    if {$install} {
        set_false_path -hold -from [K $a] -to [K $b]
        set_false_path -hold -from [K $b] -to [K $a]
    }
}
proc oq::fast {a b} {
    return [expr {min([get_property PERIOD [K $a]],[get_property PERIOD [K $b]])}]
}
proc oq::vectorFD {base width} {
    set cells {}
    for {set i 0} {$i < $width} {incr i} {
        lappend cells [single "$base $i" [reg $base $i]]
    }
    same $base [names $cells] [names [bank $base]]
    return $cells
}
proc oq::dtm {cpu} {
    variable soc
    variable install
    set dt $soc/u_dtm
    seqClock [single tck [reg $dt/req_toggle_q]] tck
    seqClock [single cpu [reg $dt/req_seen_q]] $cpu
    set t [fast tck $cpu]
    set control [expr {0.8*$t}]
    set held [expr {1.5*$t}]
    foreach {launch receive dir} {
        req_toggle_q req forward ack_toggle_q ack backward
        cancel_q cancel forward cancel_sync2 cancel_ack backward
    } {
        set a tck
        set b $cpu
        if {$dir eq "backward"} {set a $cpu; set b tck}
        set s [single $launch [reg $dt/$launch]]
        set f [single $receive [reg $dt/${receive}_sync1]]
        set g [single $receive [reg $dt/${receive}_sync2]]
        seqClock $s $a
        asyncFF [list $f $g] $b
        set d [single $receive [pin $f D]]
        direct $s $d
        direct $f [pin $g D]
        limit $s $d $control
        if {!$install} {
            timed $receive $s $d $a $b $control
            timed $receive.local $f [pin $g D] $b $b -
        }
    }
    set req [concat [vectorFD $dt/req_op_q 2] [vectorFD $dt/req_addr_q 7] \
        [vectorFD $dt/req_data_q 32]]
    countIs request $req 41
    set op [find C $dt/resp_op_q_reg.*]
    if {[llength $op] > 2} {error "response operation"}
    foreach f $op {
        if {![regexp {/resp_op_q_reg\[[01]\]$} [get_property NAME $f]]} {error $f}
    }
    set resp [concat [vectorFD $dt/resp_data_q 32] $op]
    foreach src [list $req $resp] a [list tck $cpu] b [list $cpu tck] {
        seqClock $src $a
        limit $src [K $b] $held
        if {!$install} {
            foreach c $src {
                set sinks {}
                foreach d [all_fanout -flat -endpoints_only -from [pin $c Q]] {
                    set cell [get_cells -quiet -of_objects $d]
                    if {![llength $cell]} {continue}
                    set cp [get_pins -quiet -of_objects $cell -filter {IS_CLOCK == 1}]
                    if {[llength $cp] == 1 && [clockOf $cp] eq $b} {lappend sinks $d}
                }
                foreach d [need "held $c" $sinks] {timed $c $c $d $a $b $held}
            }
        }
    }
    holdCut tck $cpu
}

namespace eval oq {
    # Only generate boundaries admit either hierarchy separator.
    variable roots {
        SOC platform/soc
        CPU platform/cpu
        FAB platform/cpu/cluster_memory/memory_fabric
        UNC platform/cpu/hart/uncached_adapter
        SLV platform/soc/bus_slave
        BRAM platform/soc/data_memory
        DTM platform/soc/u_dtm
        MEM platform/soc/gen_memory_cdc[./]memory_cdc
        DMA platform/soc/gen_cached_tier[./]gen_dma_cdc[./]dma_cdc
        MSI platform/soc/gen_msi_cdc[./]messages
        MUX platform/soc/gen_cached_tier[./]dma_interconnect
        BRG platform/soc/gen_cached_tier[./]dma_bridge
        ING platform/cpu/cluster_memory/gen_coherent_tier[./]gen_dma_ingress[./]ingress
        N10 platform/soc/gen_cached_tier[./]nic
        M10 platform/soc/gen_cached_tier[./]gen_nic_mac_10g[./]nic_mac
        C10 platform/soc/gen_cached_tier[./]gen_nic_mac_10g[./]nic_mac/u_cdc
        N1 platform/soc/gen_cached_tier[./]gen_nic_1g[./]nic_1g
        M1 platform/soc/gen_cached_tier[./]gen_nic_1g[./]nic_1g_mac
        C1 platform/soc/gen_cached_tier[./]gen_nic_1g[./]nic_1g_mac/u_cdc
    }
}

proc oq::rootOf {id} {
    variable roots
    return [dict get $roots $id]
}

proc oq::boundary {cfg enable} {
    variable roots
    variable soc
    variable master
    variable rules
    variable install
    variable cpuLimit
    set rules {}
    set install $enable
    set split [dict get $cfg split]
    set dual [dict get $cfg dual]
    set cpu [expr {$split ? "core" : "sys"}]
    same clockSet [names [get_clocks]] [dict keys [clock_spec $cfg]]
    on [single master [P $master/ar_valid_q_reg/C]] $cpu
    on [P [format {%s/rst_core_reg[^/]*/C} $soc]] sys
    dict for {id path} $roots {
        set expected [expr {$id in {DMA MEM MSI} ? $split : $id in {N1 M1 C1} ? $dual : 1}]
        if {!![llength [find C $path/.*]] != $expected} {error "wrong branch $id $path"}
    }
    if {$split} {
        set cpuLimit [expr {0.8*[fast core sys]}]
        limit [K core] [K sys] $cpuLimit
        limit [K sys] [K core] $cpuLimit
        holdCut core sys
    }
    dtm $cpu
    grayInventory $split $dual
    levels $split $dual
    resetChains $cfg
    if {!$install} {
        set ch [open constraints.tsv w]
        same rules $rules [lsort -unique $rules]
        foreach rule [lsort $rules] {puts $ch [join $rule "\t"]}
        close $ch
    }
}
