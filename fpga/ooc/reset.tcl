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

proc oq::chain {base clk n} {
    variable install
    set regs {}
    set presets {}
    for {set i 0} {$i < $n} {incr i} {
        set f [single $base.$i [reg $base/chain_q $i]]
        asyncFF $f $clk
        set pre [single $base.PRE [pin $f PRE]]
        set d [single $base.D [pin $f D]]
        if {$i == 0} {
            set g [single ground [get_cells -of_objects [driver $d]]]
            if {[get_property REF_NAME $g] ne "GND"} {error "stage zero $base"}
        } else {
            set prev [lindex $regs end]
            direct $prev $d
            set loads [get_pins -quiet -leaf -of_objects \
                [get_nets -segments -of_objects [pin $prev Q]] -filter {DIRECTION == IN}]
            same $base.shift.$i [names $loads] [names $d]
            if {!$install} {timed $base.shift.$i $prev $d $clk $clk -}
        }
        lappend regs $f
        lappend presets $pre
    }
    same $base [names $regs] [names [bank $base/chain_q]]
    return [list $regs $presets]
}
# A cdc_reset_hold synchronizer is one packed two-flop vector declared in the
# hold itself, so it has no cdc_sync stage_q hierarchy for level to descend.
proc oq::holdSync {base a b lim} {
    variable install
    set regs [vectorFD $base 2]
    asyncFF $regs $b
    lassign $regs first second
    set d [single "$base first" [pin $first D]]
    set next [single "$base second" [pin $second D]]
    direct $first $next
    set loads [get_pins -quiet -leaf -of_objects \
        [get_nets -segments -of_objects [pin $first Q]] -filter {DIRECTION == IN}]
    same "$base successor" [names $loads] [names $next]
    need "$base local use" [all_fanout -flat -endpoints_only -from [pin $second Q]]
    if {!$install} {
        timed $base.first [K $a] $d $a $b $lim
        timed $base.local $first $next $b $b -
    }
    return $d
}
proc oq::resetHolds {gen lim} {
    foreach {h a b} {
        fabric_hold_a sys core core_hold_soc sys core
        fabric_hold_b core sys core_hold_cpu core sys
    } {
        holdSync ${gen}${h}/observe_q $a $b $lim
        holdSync ${gen}${h}/req_sync_q $a $b $lim
        holdSync ${gen}${h}/ack_sync_q $b $a $lim
    }
}
proc oq::resetChains {cfg} {
    variable install
    variable mac
    variable soc
    variable rules
    set split [dict get $cfg split]
    set macs [list [rootOf C10]]
    if {[dict get $cfg dual]} {lappend macs [rootOf C1]}
    foreach c $macs {
        set cut {}
        foreach port {tx rx} i {0 1} {
            set clk [expr {$c eq [rootOf C1] ? "pcs" : $port}]
            foreach sync {sync_core sync_req} {
                lassign [chain $c/u_${port}_reset/$sync $clk 2] regs pres
                if {$sync eq "sync_core"} {
                    set src [reg $c/rst_for_${port}_q]
                } else {
                    set src [reg [format {%s/u_mac_reset/gen_domain\[%d\][./]req_q} $c $i]]
                }
                seqClock $src sys
                foreach p $pres {direct $src $p}
                lappend cut {*}$pres
            }
        }
        countIs macPresets [names $cut] 8
        same macPresets [names $cut] [names [P $c/.*chain_q_reg.*/PRE]]
        lappend rules [list assertion [names $cut]]
        if {$install} {set_false_path -to $cut}
    }
    if {[dict get $cfg por]} {powerOn $cfg}
    set gen [format {%s/gen_clock_resets[./]} $soc]
    set actual [find P [format {%s.*chain_q_reg.*/PRE} $gen]]
    if {!$split} {
        countIs pairs $actual 0
        return
    }
    if {[dict get $cfg has_reset_hold]} {resetHolds $gen $::oq::cpuLimit}
    set all {}
    set shifts 0
    foreach pair {fabric_reset debug_reset sysreset_reset ndmreset_reset} {
        foreach side {reset_a reset_b peer_b peer_a} clk {sys core sys core} {
            lassign [chain $gen$pair/$side $clk 5] r($pair,$side) p($pair,$side)
            lappend all {*}$p($pair,$side)
            incr shifts 4
        }
        foreach local {reset_a reset_b} peer {peer_a peer_b} {
            foreach pre $p($pair,$peer) {direct [lindex $r($pair,$local) 4] $pre}
        }
    }
    countIs pairPresets [names $all] 80
    same pairPresets [names $all] [names $actual]
    if {$shifts != 64} {error "reset shifts"}
}
proc oq::releases {split} {
    if {$split} {
        any reset.leaves [M reset.cpuLeafD]
        route reset.fabricToCore reset.cpuFinal reset.debug reset.cpuRecovery reset.cpuRemoval
        foreach pair {fabric_reset debug_reset sysreset_reset ndmreset_reset} {
            foreach side {reset_a reset_b peer_a peer_b} {
                route reset.$pair.$side.assert reset.$pair.$side.release
            }
        }
    } else {
        any reset.leaves [M reset.cpuLeafD]
        route reset.commonNext reset.commonCurrent reset.commonDMA
    }
    foreach use {firstRequest firstWrite fifoSource dma stale debugReceiver nic} {
        route reset.$use
    }
}

proc oq::powerOn {cfg} {
    variable install
    variable soc
    set cpu [expr {[dict get $cfg split] ? "core" : "sys"}]
    set main [format {%s/gen_power_on_reset[./]u_power_on_} $soc]
    set source [single power [reg i_power_on_rst_q]]
    seqClock $source free
    set first [stage ${main}core 0 0]
    asyncFF $first $cpu
    nextStage ${main}core $first 0 $cpu
    set sinks [dict create $cpu [pin $first D]]
    foreach name {div4 tck} clk {prog tck} {
        lassign [chain $main$name $clk 2] regs pins
        dict set sinks $clk $pins
    }
    if {[dict get $cfg has_reset_hold]} {
        lassign [chain [format {%s/gen_soc_power_on[./]preset} $soc] sys 2] regs pins
        dict lappend sinks sys {*}$pins
        if {[dict get $cfg split]} {
            lassign [chain [format {%s/gen_cpu_power_on[./]preset} $soc] core 2] regs pins
            dict lappend sinks core {*}$pins
        }
    }
    dict for {clk pins} $sinks {
        set bound [expr {0.8*[fast free $clk]}]
        foreach d $pins {
            direct $source $d
            limit $source $d $bound
            if {!$install} {timed power.$clk $source $d free $clk $bound}
        }
    }
}
