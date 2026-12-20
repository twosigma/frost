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
            if {$i == 2 && [string match *core_reset/peer_a $base]} {
                need earlyTap $loads
                if {$d ni $loads || [llength $loads] < 2} {error "lost early tap"}
            } else {same $base.shift.$i [names $loads] [names $d]}
            if {!$install} {timed $base.shift.$i $prev $d $clk $clk -}
        }
        lappend regs $f
        lappend presets $pre
    }
    same $base [names $regs] [names [bank $base/chain_q]]
    return [list $regs $presets]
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
    if {[dict get $cfg has_reset_hold]} {
        level ${gen}core_hold/observe 0 1 sys core $::oq::cpuLimit
        level ${gen}core_hold/acknowledge 0 1 core sys $::oq::cpuLimit
    }
    set all {}
    set shifts 0
    foreach pair {fabric_reset core_reset debug_reset} {
        foreach side {reset_a reset_b peer_b peer_a} clk {sys core sys core} {
            lassign [chain $gen$pair/$side $clk 3] r($pair,$side) p($pair,$side)
            lappend all {*}$p($pair,$side)
            incr shifts 2
        }
        foreach local {reset_a reset_b} peer {peer_a peer_b} {
            foreach pre $p($pair,$peer) {direct [lindex $r($pair,$local) 2] $pre}
        }
    }
    countIs pairPresets [names $all] 36
    same pairPresets [names $all] [names $actual]
    if {$shifts != 24} {error "reset shifts"}
}
proc oq::releases {split} {
    if {$split} {
        set base {platform/soc/gen_clock_resets[./]core_reset/peer_a/chain_q}
        set tap [reg $base 1]
        set final [reg $base 2]
        set pre [M reset.cpuLeafPRE]
        q reset.early $tap $pre
        q reset.final $final [M reset.dmaLoads]
        route reset.fabricToCore reset.cpuFinal reset.debug reset.cpuRecovery reset.cpuRemoval
        foreach pair {fabric_reset core_reset debug_reset} {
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
    if {[dict get $cfg split] && [dict get $cfg has_reset_hold]} {
        lassign [chain [format {%s/gen_soc_power_on[./]preset} $soc] sys 2] regs pins
        dict set sinks sys $pins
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
