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
    variable tier {platform/soc/gen_cached_tier[./]}
    variable mac {platform/soc/gen_cached_tier[./]gen_nic_mac_10g[./]nic_mac}
}
proc oq::stage {base s i} {
    return [single "$base $s $i" [ff [format {%s/stage_q_reg\[%d\]\[%d\]} $base $s $i]]]
}
proc oq::nextStage {base first i clk {stages 2}} {
    variable install
    set prev $first
    for {set k 1} {$k < $stages} {incr k} {
        set f [stage $base $k $i]
        asyncFF $f $clk
        set d [pin $f D]
        direct $prev $d
        set loads [get_pins -quiet -leaf -of_objects \
            [get_nets -segments -of_objects [pin $prev Q]] -filter {DIRECTION == IN}]
        same "$base successor" [names $loads] [names $d]
        if {!$install} {timed $base.local $prev $d $clk $clk -}
        set prev $f
    }
    need "$base local use $i" [all_fanout -flat -endpoints_only -from [pin $prev Q]]
}
proc oq::gray {parent role width a b nic} {
    variable install
    variable grayPins
    variable grayLog
    variable grayCount
    variable cpuLimit
    set base $parent/sync_$role
    set stem [expr {$role eq "gray" ? "src" : $role}]
    set lim 3.0
    if {!$nic} {set lim $cpuLimit}
    set src {}
    set dst {}
    for {set i 0} {$i < $width} {incr i} {
        set f [stage $base 0 $i]
        asyncFF $f $b
        set d [single "$f D" [pin $f D]]
        set q [driver $d]
        set c [single "$d launch" [get_cells -of_objects $q]]
        set form gray
        if {$i == $width-1} {set form {(gray|bin)}}
        set re [format {^%s/%s_%s_q_reg\[%d\](_rep(__[0-9]+)?)?$} $parent $stem $form $i]
        if {![regexp $re [get_property NAME $c]] ||
            ![string match FD* [get_property REF_NAME $c]] ||
            [get_property REF_PIN_NAME $q] ne "Q" || $c in $src || $d in $grayPins} {
            error "Gray driver or duplicate $base $i $q"
        }
        seqClock $c $a
        nextStage $base $f $i $b
        lappend src $c
        lappend dst $f
        lappend grayPins $d
        puts $grayLog [join [list $base $i $a $b $c $d $lim 3.000] "\t"]
        if {!$install} {timed $base.$i $c $d $a $b $lim}
    }
    countIs $base [names $src] $width
    countIs $base [names $dst] $width
    if {$nic} {limit $src $dst 3.000}
    if {$install} {
        set_bus_skew 3.000 -from $src -to $dst
    }
    incr grayCount
}
proc oq::fifo {path width writer reader nic} {
    gray $path wptr $width $writer $reader $nic
    gray $path rptr $width $reader $writer $nic
}
proc oq::grayInventory {split dual} {
    variable tier
    variable mac
    variable soc
    variable grayLog
    variable grayPins
    variable grayCount
    set grayLog [open [expr {$::oq::install ? "install.tsv" : "skew_groups.tsv"}] w]
    set grayPins {}
    set grayCount 0
    set c $mac/u_cdc
    fifo $c/u_tx_fifo 10 sys tx 1
    fifo $c/u_rx_fifo 14 rx sys 1
    fifo $c/u_tx_csum_fifo 6 sys tx 1
    foreach e {0 1 2 3 4 5 8 9 10 15} {
        set domain [expr {$e in {4 5 9 10} ? "tx" : "rx"}]
        gray [format {%s/g_events\[%d\][./]u_count} $c $e] gray 8 $domain sys 1
    }
    if {$split} {
        set memory [format {%s/gen_memory_cdc[./]memory_cdc} $soc]
        set dma [format {%sgen_dma_cdc[./]dma_cdc} $tier]
        foreach path [list $memory $dma] a {core sys} b {sys core} {
            foreach ch {aw w ar} {fifo $path/${ch}_fifo 3 $a $b 0}
            foreach ch {b r} {fifo $path/${ch}_fifo 3 $b $a 0}
        }
        fifo [format {%s/gen_msi_cdc[./]messages} $soc] 4 sys core 0
    }
    if {$dual} {
        set c [rootOf C1]
        fifo $c/u_tx_fifo 10 sys pcs 1
        fifo $c/u_tx_csum_fifo 6 sys pcs 1
        fifo $c/u_rx_fifo 14 pcs sys 1
        foreach e {0 1 2 4 6 7 8 9 10 11 12 13 15 16 17 18 19 20} {
            gray [format {%s/g_events\[%d\][./]u_count} $c $e] gray 8 pcs sys 1
        }
    }
    close $grayLog
    if {$grayCount != 16+22*$split+24*$dual} {error "Gray groups"}
    countIs gray [names $grayPins] [expr {140+68*$split+204*$dual}]
    set found [P {platform/.*[./]sync_(wptr|rptr|gray)/stage_q_reg\[0\].*/D}]
    same gray [names $grayPins] [names $found]
}

proc oq::auditSkew {} {
    set expected {}
    foreach row [::rows skew_groups.tsv] {
        lassign [countIs skew [split $row "\t"] 8] id i a b src dst bound limit
        if {![dict exists $expected $id]} {dict set expected $id {}}
        if {$limit!=3.0 || $bound<=0 || $i!=[llength [dict get $expected $id]]} {
            error "skew group $id bit $i"
        }
        dict lappend expected $id [string range $dst 0 end-2]
    }
    set report [open skew.normalized.rpt w]
    set ids {}
    set current ""
    set results {}
    set active ""
    foreach line [::rows skew.rpt] {
        puts $report [string map {/u_count/ .u_count/} $line]
        if {[regexp {^Id:\s+([0-9]+)\s*$} $line -> id]} {
            if {$id in $ids || $current ne ""} {error "duplicate or empty skew $id"}
            lappend ids $id
            set current $id
            set active $id
        }
        if {[regexp {^set_bus_skew .* -to (.+) ([0-9]+[.][0-9]+)$} $line -> dest limit]} {
            if {$current eq "" || $limit != 3.0} {error "skew limit $line"}
            set matches {}
            dict for {key cells} $expected {
                set all 1
                foreach cell $cells {if {[string first $cell $dest] < 0} {set all 0}}
                if {$all} {lappend matches $key}
            }
            dict unset expected [single "skew id $current" $matches]
            set current ""
        }
        if {[regexp {^Slack\s+\((MET|VIOLATED)\)\s*:\s*([-0-9.]+)ns} $line -> status value]} {
            if {[finite skew $value] < 0 || $status ne "MET"} {error "skew failure $line"}
            if {$active eq "" || $current ne ""} {error "unassociated result $line"}
            dict set results $active $value
        }
    }
    close $report
    if {[dict size $expected] || $current ne "" || [dict size $results] != [llength $ids]} {error "skew membership"}
    ::require_skew_coverage x3 skew.normalized.rpt
}
