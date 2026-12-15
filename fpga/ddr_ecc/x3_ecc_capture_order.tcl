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

# Run only with the BRAM UART partner. See README.md for prerequisites,
# interpretation of timing candidates, and recovery after a partial run.
set script_dir [file dirname [file normalize [info script]]]
source [file join $script_dir .. common hw_session.tcl]
source [file join $script_dir .. common ddr_axi.tcl]
source [file join $script_dir x3_ecc_inject.tcl]
source [file join $script_dir x3_ecc_checks.tcl]

proc x3::receive {} {
    variable uart
    set deadline [expr {[clock milliseconds] + 5000}]
    while {[clock milliseconds] < $deadline} {
        if {[gets $uart line] >= 0} {
            puts [string trim $line]
            return [string trim $line]
        }
        after 1
    }
    error "UART timeout"
}

proc x3::command {op {arg 0}} {
    variable uart
    puts -nonewline $uart [format %s%08x $op $arg]
    if {$op in {S T}} {
        set ack [receive]
        if {$ack ne "X3ECC STREAM"} {error "Stream did not start: $ack"}
        try {
            sample $op $arg
        } finally {
            puts -nonewline $uart !
        }
    }
    return [decode [receive] $op $arg]
}

proc x3::snapshot {} {
    variable axi
    set ctrl [dict create status [x3_read $axi 0x40000000] count [x3_read $axi 0x4000000c] \
                  cfa [x3_read $axi 0x400001c0 2] ufa [x3_read $axi 0x400002c0 2]]
    dict with ctrl {}
    puts [format "CTRL status=%x count=%d CE_FFA=%016x UE_FFA=%016x" $status $count $cfa $ufa]
    return $ctrl
}

proc x3::idle {count} {
    # The app waits for at least three polls before clearing software flags.
    # Thus the reader sees UE low and synchronizes any JTAG count change.
    set baseline [command Q]
    set ctrl [snapshot]
    foreach key {status cfa ufa} {expect $key [dict get $ctrl $key] 0}
    expect CE_CNT [dict get $ctrl count] $count
    foreach key {reads traps status} {expect $key [dict get $baseline $key] 0}
    return $baseline
}

proc x3::sample {op pa} {
    variable axi
    variable lines
    if {$op eq "S"} {
        # CE is cleared autonomously. The status and two beats are separate
        # samples. Retry an intervening clear, never accept a partial value.
        set want [dict get $lines $pa]
        for {set i 0} {$i < 16} {incr i} {
            set status [x3_read $axi 0x40000000]
            set raw [x3_read $axi 0x400001c0 2]
            puts [format "LIVE ECC_STATUS=%x CE_FFA=%016x" $status $raw]
            if {$status == 2 && $raw == $want} {return}
            if {$status & ~2 || ($raw & 0xffffffff) ni [list 0 [expr {$want & 0xffffffff}]] ||
                ($raw >> 32) ni [list 0 [expr {$want >> 32}]]} {
                error "Unexpected live capture"
            }
        }
        error "No complete live CE capture"
    }
    # Split the host read around a W1C as the reader repeatedly collects
    # both halves. A host sample may tear. Never use it as a reference.
    for {set i 0} {$i < 32} {incr i} {
        set hi [x3_read $axi 0x400001c4]
        x3_write $axi 0x40000000 00000002
        set lo [x3_read $axi 0x400001c0]
        puts [format "SPLIT high=%08x W1C low=%08x" $hi $lo]
        check_split $hi $lo
    }
}

proc x3::store {pa kind} {
    variable axi
    x3_inject $axi $pa $kind a55aa55a
}

proc x3::single {pa kind} {
    variable axi
    set count [x3_read $axi 0x4000000c]
    store $pa $kind
    set start [idle $count]
    set op [expr {$kind eq "ce" ? "S" : "R"}]
    set case [expr {$op eq "S" ? "stream" : $kind}]
    set end [command $op $pa]
    verify $case $pa $start $end [snapshot] $count
    if {$kind eq "ue"} {
        x3_write $axi 0x40000000 00000001
        idle $count
    }
    store $pa clean
    puts "CHECKED $kind $pa"
}

proc x3::threshold {} {
    variable axi
    variable a
    store $a ce
    x3_write $axi 0x4000000c 00000000
    set prev [idle 0]
    foreach op {N R R} kind {train ce ce} count {0 127 1} {
        set current [command $op $a]
        verify $kind $a $prev $current [snapshot] $count
        set prev $current
    }
    store $a clean
    puts "CHECKED CE_CNT 0 -> 127 -> 1 -> 2, CE_COUNT +129"
}

proc x3::split_reads {} {
    variable axi
    variable a
    variable b
    store $a ce
    store $b ce
    set count [x3_read $axi 0x4000000c]
    set start [idle $count]
    set end [command T]
    verify split $a $start $end [snapshot] $count
    store $a clean
    store $b clean
    puts "CHECKED split reads, JTAG placement inside reader quartet unconfirmed"
}

proc x3::sweep {kind} {
    variable axi
    variable a
    variable b
    store $a ce
    store $b $kind
    set observed {}
    set phases {-4096}
    for {set delta -384} {$delta <= 768} {incr delta 8} {lappend phases $delta}
    lappend phases 4096
    foreach delta $phases {
        set count [expr {$kind eq "ce" ? 127 : 0}]
        x3_write $axi 0x4000000c [format %08x $count]
        set start [idle $count]
        set delay [expr {262144 + $delta}]
        set end [command D $delay]
        set measured [dict get $end delay]
        if {$measured < $delay || $measured > $delay + 256} {error "Delay out of range"}
        set inside [expr {abs($delta) < 4096}]
        set result [verify ce_$kind $b $start $end [snapshot] $count $inside]
        if {!$inside && $kind eq "ce" && $result ne [expr {$delta < 0 ? "before" : "after"}]} {
            error "Failed rewrite guard"
        }
        dict incr observed $result
        puts "PHASE ce_$kind target=$delay measured=$measured $result"
        if {$kind eq "ue"} {x3_write $axi 0x40000000 00000001}
    }
    store $a clean
    store $b clean
    puts "SWEEP ce_$kind $observed"
    foreach outcome [expr {$kind eq "ue" ? {same_candidate next_candidate} : {rewrite_candidate}}] {
        if {![dict exists $observed $outcome]} {puts "UNOBSERVED $outcome"}
    }
}

proc x3::run {port} {
    variable axi
    variable uart
    variable a
    variable lines
    set device [lindex [get_hw_devices] 0]
    frost_check_hw_part x3 $device
    refresh_hw_device -update_hw_probes false $device
    set axi [find_ddr_hw_axi]
    if {$axi eq ""} {error "Missing DDR master"}
    set uart [open $port r+]
    try {
        fconfigure $uart -mode 115200,n,8,1 -handshake none -translation binary -blocking 0 -buffering none
        read $uart
        set initial [idle 0]
        foreach key {ce ue rd wr axi ca ua} {expect $key [dict get $initial $key] 0}
        single $a clean
        # The first CE is the injection pilot. Stop before UE unless both
        # the live capture and corrected CPU reads agree.
        dict for {pa raw} $lines {
            single $pa ce
            single $pa ue
        }
        threshold
        split_reads
        sweep ce
        # Leave a different prior UE address for retention checks.
        single $a ue
        sweep ue
        idle 1
        puts "X3ECC CHECKS PASS (cycle placement unconfirmed)"
    } finally {
        close $uart
    }
}

if {$argc != 2 || [lindex $argv 0] eq "" || [lindex $argv 1] eq ""} {
    error "Expected exact X3 target and UART device"
}
lassign $argv target port
frost_hw_session "" "" $target {x3::run $port}
