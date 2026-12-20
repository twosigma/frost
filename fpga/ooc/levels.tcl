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

proc oq::level {base first n a b lim {depth 2}} {
    variable install
    set pins {}
    for {set i $first} {$i < $first+$n} {incr i} {
        set f [stage $base 0 $i]
        asyncFF $f $b
        set d [single $base [pin $f D]]
        nextStage $base $f $i $b $depth
        if {$lim eq "3.0"} {limit [K $a] $d $lim}
        if {!$install} {timed $base.$i [K $a] $d $a $b $lim}
        lappend pins $d
    }
    return $pins
}
proc oq::mail {path width a b lim} {
    variable install
    if {$lim eq "3.0"} {
        set src [vectorFD $path/payload_q $width]
        set dst [vectorFD $path/o_dst_data $width]
    } else {
        set src {}
        set dst {}
        for {set i 0} {$i < $width} {incr i} {
            set re [format {_reg\[%d\](_rep(__[0-9]+)?)?} $i]
            set from [find C $path/payload_q$re]
            set to [find C $path/o_dst_data$re]
            if {![llength $from] && ![llength $to]} {
                puts "REVIEW_PRUNED $path $i"
                continue
            }
            lappend src [single $path.$i $from]
            lappend dst [single $path.$i $to]
        }
        need $path $src
        same $path.launch [names $src] [names [bank $path/payload_q]]
        same $path.capture [names $dst] [names [bank $path/o_dst_data]]
    }
    seqClock $src $a
    seqClock $dst $b
    if {$lim eq "3.0"} {limit $src $dst $lim}
    if {!$install} {
        foreach s $src f $dst {timed $path $s [pin $f D] $a $b $lim}
    }
    set req [level $path/sync_request 0 1 $a $b $lim]
    set ack [level $path/sync_acknowledge 0 1 $b $a $lim]
    direct [reg $path/request_q] $req
    direct [reg $path/acknowledge_q] $ack
    return [concat $req $ack]
}
proc oq::levels {split dual} {
    variable mac
    variable tier
    variable soc
    variable cpuLimit
    variable grayPins
    set c $mac/u_cdc
    set seen {}
    foreach {box width a b} {
        u_rx_limit 44 sys rx u_mac_rx_mbx 48 sys rx
        u_tx_cfg_mbx 64 sys tx u_pause_ev_mbx 16 rx tx
    } {lappend seen {*}[mail $c/$box $width $a $b 3.0]}
    foreach {path n a b} {
        u_clk_ok_sync 2 free sys u_desc_starved_sync 1 sys rx
        u_rx_status_sync 5 rx sys u_tx_status_sync 1 tx sys
        u_rx_rst_to_tx 1 rx tx u_tx_rst_to_rx 1 tx rx u_pause_lvl_sync 3 rx tx
        u_tx_reset/sync_gen 1 sys tx u_rx_reset/sync_gen 1 sys rx
    } {lappend seen {*}[level $c/$path 0 $n $a $b 3.0]}
    foreach i {0 1} a {tx rx} {
        set path [format {%s/u_mac_reset/gen_domain\[%d\][./]sync_far} $c $i]
        lappend seen {*}[level $path 0 3 $a sys 3.0]
    }
    lappend seen {*}[level $mac/u_mac/fault_sync 0 2 rx tx 3.0 2]
    lappend seen {*}[level $mac/u_mac/startup_request 0 1 tx rx 3.0 2]
    lappend seen {*}[level $mac/u_mac/startup_reply 0 1 rx tx 3.0 3]
    set phy ${tier}nic/u_phy_status_sync
    lappend seen {*}[level $phy 1 2 free sys 3.0]
    set actual [P [format {%s/.*stage_q_reg\[0\]\[[0-9]+\]/D} $mac]]
    set expected $seen
    foreach p $grayPins {
        if {[regexp [format {^%s/} $mac] [get_property NAME $p]]} {lappend expected $p}
    }
    set livePhy [P [format {%s/stage_q_reg\[0\]\[[12]\]/D} $phy]]
    same nicStages [names $expected] [names [concat $actual $livePhy]]
    if {$dual} {dualLevels}
    if {$split} {
        set ctl [format {%s/gen_cpu_controls[./]} $soc]
        set dbg [format {%s/gen_debug_slice_cdc[./]} $soc]
        level ${ctl}interrupt_sync 0 4 sys core $cpuLimit
        mail ${ctl}timer_snapshot 64 sys core $cpuLimit
        mail ${dbg}requests 48 core sys $cpuLimit
        mail ${dbg}stores 101 sys core $cpuLimit
        set obs [format {%s/gen_diagnostic_cdc[./]observations} $soc]
        if {[llength [find C $obs/.*]]} {
            mail $obs 137 core sys $cpuLimit
        } else {puts "REVIEW_ABSENT $obs"}
    }
}

proc oq::dualLevels {} {
    set c [rootOf C1]
    foreach {box width} {u_rx_limit 44 u_mac_rx_mbx 48 u_tx_cfg_mbx 64} {
        mail $c/$box $width sys pcs 3.0
    }
    foreach {path bits a b} {
        u_clk_ok_sync 2 pcs sys u_desc_starved_sync 1 sys pcs
        u_tx_status_sync 1 pcs sys u_tx_reset/sync_gen 1 sys pcs u_rx_reset/sync_gen 1 sys pcs
    } {level $c/$path 0 $bits $a $b 3.0}
    foreach i {0 1} {
        level [format {%s/u_mac_reset/gen_domain\[%d\][./]sync_far} $c $i] 0 3 pcs sys 3.0
    }
    foreach bit {0 2 4} {level $c/u_rx_status_sync $bit 1 pcs sys 3.0}
    level [format {%s/gen_raw_loopback[./]u_loop_sync} [rootOf M1]] 0 1 sys pcs 3.0
    set phy [rootOf N1]/u_phy_status_sync
    foreach bit {1 4} {level $phy $bit 1 pcs sys 3.0}
    set lock [level $phy 2 1 free sys 3.0]
    direct [single cdr [reg i_nic_1g_cdr_lock_q]] $lock
    # Shared PCS clock. Do not install asynchronous constraints here.
    mail $c/u_pause_ev_mbx 16 pcs pcs -
    foreach {path n} {u_pause_lvl_sync 3 u_tx_rst_to_rx 1 u_rx_rst_to_tx 1} {
        level $c/$path 0 $n pcs pcs -
    }
}
