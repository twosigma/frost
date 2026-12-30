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

# Run the DDR transactions of a get_hw_axi_txns pattern on the JTAG-AXI master
# axi, and return "" when they succeeded, else what was reported. An RVY design
# answers DECERR to an access it refuses. Vivado keeps the responses on the
# master's hw_axi object, not on the transactions: STATUS.BRESP for writes and
# STATUS.RRESP for reads, as of refresh_hw_axi. A caller that queues several
# transactions queues them at ascending addresses, so that a queue which reaches
# refused memory also ends there. response_var, when given, is set to the
# response that was read, or to "" when the master reports none.
proc frost_run_ddr_txns {axi pattern property {response_var ""}} {
    set failed [catch {run_hw_axi [get_hw_axi_txns $pattern]} message]
    set response ""
    catch {
        set master [get_hw_axis $axi]
        refresh_hw_axi $master
        set response [get_property $property $master]
    }
    if {$response_var ne ""} {
        upvar 1 $response_var seen
        set seen $response
    }
    if {$response eq ""} {
        puts "WARNING: $axi reports no $property, so no response was checked"
    } elseif {![regexp -nocase {^\s*(okay|(0b)?0+)\s*$} $response]} {
        return "response '$response' from $axi[expr {$failed ? ": $message" : ""}]"
    }
    return [expr {$failed ? $message : ""}]
}
