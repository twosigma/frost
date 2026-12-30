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

source [file join [file dirname [file normalize [info script]]] .. .. sw common ddr_layout.tcl]

# X3 only. The caller identifies jtag_axi_ddr without a write, checks the
# device and parks the CPU in BRAM. Use one master and no other DDR writers.
# Every response must be OKAY: a design with a capability tag table refuses the
# injection register's writes, and DDR accesses while the processor runs.
proc x3_run {axi txn property access} {
    set refused [frost_run_ddr_txns $axi $txn $property]
    if {$refused eq ""} {return}
    if {[regexp -nocase {decerr} $refused]} {
        append refused ". A design with a capability tag table refuses ECC\
            injection, which needs an image built with --no-rvy"
    }
    error "Refused $access: $refused"
}

proc x3_write {axi address data} {
    set beats [expr {[string length $data] / 8}]
    create_hw_axi_txn ecc_write [get_hw_axis $axi] -type write \
        -address [format 0x%08x $address] -len $beats -data $data
    try {
        x3_run $axi ecc_write STATUS.BRESP "write of [format 0x%08x $address]"
    } finally {
        delete_hw_axi_txn [get_hw_axi_txns ecc_write]
    }
}

proc x3_read {axi address {beats 1}} {
    create_hw_axi_txn ecc_read [get_hw_axis $axi] -type read \
        -address [format 0x%08x $address] -len $beats
    try {
        x3_run $axi ecc_read STATUS.RRESP "read of [format 0x%08x $address]"
        set data [get_property DATA [get_hw_axi_txns ecc_read]]
        regsub -all {[_[:space:]]} $data "" data
        if {![string is xdigit -strict $data] || [string length $data] != 8 * $beats} {
            error "Bad reply from [format 0x%08x $address]: $data"
        }
        return [expr {0 + "0x$data"}]
    } finally {
        delete_hw_axi_txn [get_hw_axi_txns ecc_read]
    }
}

# PG150 FI_D0 is write-only and consumed by the next write after encoding.
# Each mask changes just the first ECC word. One aligned 16-beat burst
# supplies the entire 512-bit controller word without a read/modify/write.
proc x3_inject {axi pa kind word} {
    if {$pa < 0x80000000 || $pa > 0xbfffffc0 || $pa % 64 != 0} {
        error "Expected an aligned X3 DDR physical line address"
    }
    if {![regexp {^[0-9a-fA-F]{8}$} $word]} {error "Expected eight hex digits"}
    set mask [dict get {clean 00000000 ce 00000001 ue 00000003} $kind]
    if {[x3_read $axi 0x40000008] != 1} {error "ECC checking disabled"}
    x3_write $axi 0x40000300 $mask
    x3_write $axi [expr {$pa - 0x80000000}] [string repeat $word 16]
}
