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

# The UART partner and the JTAG registers share mock DDR contents and ECC
# state. Replies are queued synchronously so the test needs no serial device.
namespace eval mock {
    variable reply ""
    variable stream {}
    variable memory {}
    variable injection ""
    variable ce_count 0
    variable ce_ffa 0
    variable ue_ffa 0
    variable record
    array set record {ce 0 ue 0 rd 0 wr 0 axi 0 ca 0 ua 0 polls 0x7cc}
}

proc mock::axi_read {axi address {beats 1}} {
    variable ce_count
    variable ce_ffa
    variable ue_ffa
    variable stream
    variable record
    if {$axi ne "ddr"} {error "Unexpected AXI master $axi"}
    switch -- [format %08x/%d $address $beats] {
        40000000/1 {return [expr {2 * ($ce_ffa != 0) + ($ue_ffa != 0)}]}
        40000008/1 {return 1}
        4000000c/1 {return $ce_count}
        400001c0/1 {return [expr {$ce_ffa & 0xffffffff}]}
        400001c0/2 {return $ce_ffa}
        400001c4/1 {
            # Place a fresh alternating CE before each split sample.
            if {[lindex $stream 0] eq "T"} {
                set pa [expr {$record(reads) % 2 ? $::x3::b : $::x3::a}]
                probe $pa
                set ce_ffa [raw_capture $pa]
            }
            return [expr {$ce_ffa >> 32}]
        }
        400002c0/2 {return $ue_ffa}
        default {error "Unexpected AXI read $address ($beats beats)"}
    }
}

proc mock::axi_write {axi address data} {
    variable ce_count
    variable ce_ffa
    variable ue_ffa
    variable injection
    variable memory
    if {$axi ne "ddr"} {error "Unexpected AXI master $axi"}
    switch -- [format %08x $address] {
        40000000 {
            switch -- $data {
                00000001 {set ue_ffa 0}
                00000002 {set ce_ffa 0}
                default {error "Unexpected status write $data"}
            }
        }
        4000000c {scan $data %x ce_count}
        40000300 {set injection [dict get {00000000 clean 00000001 ce 00000003 ue} $data]}
        default {
            if {$address < 0 || $address > 0x3fffffc0 || $address % 64 != 0 ||
                $injection eq "" || $data ne [string repeat a55aa55a 16]} {
                error "Unexpected DDR write $address"
            }
            dict set memory [expr {$address + 0x80000000}] $injection
            set injection ""
        }
    }
}

proc mock::kind {pa} {
    variable memory
    return [dict get $memory [expr {$pa + 0}]]
}

proc mock::raw_capture {pa} {
    return [dict get $::x3::lines [format 0x%08x $pa]]
}

proc mock::probe {pa} {
    variable ce_count
    variable ue_ffa
    variable record
    incr record(reads)
    switch -- [kind $pa] {
        ce {
            incr record(ce)
            set record(status) [expr {$record(status) | 0x11}]
            set record(ca) $pa
            incr ce_count
            if {$ce_count == 128} {set ce_count 1}
        }
        ue {
            incr record(ue)
            incr record(rd)
            incr record(traps)
            set record(tval) $pa
            set record(status) [expr {$record(status) | 0x26}]
            set record(axi) 0x704
            set record(ua) $pa
            set ue_ffa [raw_capture $pa]
        }
    }
}

proc mock::partner {bytes} {
    variable reply
    variable stream
    variable ce_count
    variable ce_ffa
    variable record
    if {$bytes eq "!" && $stream ne {}} {
        lassign $stream op arg
        set stream {}
        set ce_ffa 0
        if {$op eq "S"} {for {set i 0} {$i < 3} {incr i} {probe $arg}}
        incr record(polls) 3
    } else {
        if {$stream ne {} || ![regexp {^([QRNSTD])([0-9a-f]{8})$} $bytes -> op hex]} {
            error "Unexpected UART write $bytes"
        }
        scan $hex %x arg
        array set record {reads 0 traps 0 tval 0 status 0 delay 0}
        incr record(polls) 3
        switch -- $op {
            R {probe $arg}
            N {for {set i 0} {$i < 127} {incr i} {probe $arg}}
            S - T {
                if {$op eq "S"} {
                    if {[kind $arg] ne "ce"} {error "Missing CE for stream $op"}
                    set ce_ffa [raw_capture $arg]
                }
                set stream [list $op $arg]
                append reply "X3ECC STREAM\n"
                return
            }
            D {
                set record(delay) $arg
                set wraps [expr {$ce_count == 127}]
                probe $::x3::a
                probe $::x3::b
                # Model the count rewrite after both probes on early CE pairs.
                if {$wraps && [kind $::x3::b] eq "ce" && $arg < 262144} {
                    set ce_count 1
                    set record(ca) $::x3::a
                }
            }
        }
    }

    set fields [list X3ECC $op [format %x $arg]]
    foreach key {reads traps tval status ce ue rd wr axi ca ua polls delay} {
        lappend fields [format %x $record($key)]
    }
    append reply [join $fields] "\n"
}

proc mock::uart {method channel args} {
    variable reply
    switch -- $method {
        initialize {return {initialize finalize watch read write configure}}
        finalize {}
        watch {}
        configure {
            if {$args ni {{-mode 115200,n,8,1} {-handshake none}}} {
                error "Unexpected UART configuration $args"
            }
        }
        read {
            if {$reply eq ""} {return -code error EAGAIN}
            set size [lindex $args 0]
            set chunk [string range $reply 0 [expr {$size - 1}]]
            set reply [string range $reply $size end]
            return $chunk
        }
        write {
            set bytes [lindex $args 0]
            partner $bytes
            return [string length $bytes]
        }
    }
}

rename ::open {}
proc open {port mode} {
    if {$port ne "mock-uart" || $mode ne "r+"} {error "Unexpected UART open $port $mode"}
    return [chan create {read write} mock::uart]
}

proc get_hw_devices {} {return mock-device}
proc refresh_hw_device {args} {}
proc get_hw_axis {} {return ddr}
proc get_property {key object} {
    return [dict get {mock-device {PART xcu26_ux35} ddr {CELL_NAME jtag_axi_ddr NAME ddr}} $object $key]
}

proc mock::session {host url target body} {
    if {$host ne "" || $url ne "" || $target ne "mock-x3"} {error "Unexpected session target"}
    interp alias {} x3_read {} mock::axi_read
    interp alias {} x3_write {} mock::axi_write
    uplevel 1 $body
}

# Install the session stub after the entry point sources the real definition.
proc mock::replace_session {command code result op} {
    if {$code == 0 && [file tail [lindex $command end]] eq "hw_session.tcl"} {
        interp alias {} frost_hw_session {} mock::session
    }
}

trace add execution ::source leave mock::replace_session
set argv {mock-x3 mock-uart}
set argc [llength $argv]
# The entry point sources x3_ecc_checks.tcl in this same interpreter.
source x3_ecc_capture_order.tcl
