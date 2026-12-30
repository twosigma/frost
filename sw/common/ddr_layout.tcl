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

# The DDR layout of a capability design for the Vivado JTAG tools, read from
# ddr_layout.mk, and the responses of their DDR transactions.

set ::frost_ddr_layout_mk \
    [file normalize [file join [file dirname [info script]] ddr_layout.mk]]

# Each board's DDR, the JTAG master's memory window from region offset zero.
set ::frost_board_ddr_bytes [dict create x3 0x40000000 vcu118 0x80000000]

# The bytes of a DDR bank of ddr_bytes below the capability tag table.
proc frost_ddr_data_bytes {ddr_bytes} {
    set channel [open $::frost_ddr_layout_mk r]
    try {
        set text [read $channel]
    } finally {
        close $channel
    }
    if {![regexp -line {^override FROST_TAG_GRANULE_BYTES := ([0-9]+)$} $text -> granule]} {
        error "$::frost_ddr_layout_mk does not define FROST_TAG_GRANULE_BYTES"
    }
    return [expr {$ddr_bytes - $ddr_bytes / (8 * $granule)}]
}

# Run the DDR transactions of a get_hw_axi_txns pattern and return "" when every
# response (BRESP for writes, RRESP for reads) is OKAY, else what was reported.
# An RVY design answers DECERR to an access it refuses.
proc frost_run_ddr_txns {pattern property} {
    set txns [get_hw_axi_txns $pattern]
    set failed [catch {run_hw_axi $txns} message]
    foreach txn $txns {
        set response ""
        catch {set response [get_property $property $txn]}
        if {![regexp -nocase {^\s*(okay|(0b)?0+)\s*$} $response]} {
            return "response '$response' of $txn[expr {$failed ? ": $message" : ""}]"
        }
    }
    return [expr {$failed ? $message : ""}]
}
