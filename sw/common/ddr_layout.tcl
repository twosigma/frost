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

# Refresh a JTAG-AXI master and read one status property, returning a dict with:
#   refreshed - 1 when get_hw_axis and refresh_hw_axi succeeded, else 0
#   response  - the refreshed property value, or "" if absent or unreadable
proc frost_read_axi_status_property {axi property} {
    set refreshed 0
    set response ""
    if {![catch {
        set master [get_hw_axis $axi]
        refresh_hw_axi $master
        set refreshed 1
    }]} {
        catch {set response [get_property $property $master]}
    }
    return [dict create refreshed $refreshed response $response]
}

# Run the DDR transactions of a get_hw_axi_txns pattern on the JTAG-AXI master
# axi, refreshing the master immediately before and after so callers can tell a
# freshly recorded refusal from a retained status after an aborted run.
# Returns a dict with:
#   before_refreshed - 1 when the pre-run refresh succeeded, else 0
#   before_response  - the pre-run property value, or "" if absent/unreadable
#   failed           - 1 when run_hw_axi raised an error, else 0
#   message          - the run_hw_axi error text when failed, else ""
#   refreshed        - 1 when the post-run refresh succeeded, else 0
#   response         - the post-run property value, or "" if absent/unreadable
# Vivado keeps the last response of each direction on the master's hw_axi
# object, not on the transactions: STATUS.BRESP for writes and STATUS.RRESP
# for reads, as of refresh_hw_axi.
proc frost_run_ddr_txn_status {axi pattern property} {
    set before [frost_read_axi_status_property $axi $property]
    set failed [catch {run_hw_axi [get_hw_axi_txns $pattern]} message]
    set after [frost_read_axi_status_property $axi $property]
    return [dict create \
        before_refreshed [dict get $before refreshed] \
        before_response [dict get $before response] \
        failed $failed \
        message [expr {$failed ? $message : ""}] \
        refreshed [dict get $after refreshed] \
        response [dict get $after response]]
}

# Format why a DDR transaction status dict is not a clean OKAY, or return ""
# when run_hw_axi and refresh_hw_axi succeeded and the refreshed property is
# OKAY.
proc frost_format_ddr_txn_failure {axi property status} {
    set failed [dict get $status failed]
    set message [dict get $status message]
    set refreshed [dict get $status refreshed]
    set response [dict get $status response]
    set run [expr {$failed ? ": $message" : ""}]
    if {!$refreshed} {
        return "could not refresh $axi$run"
    }
    if {$response eq ""} {
        return "no $property on $axi$run"
    }
    if {![regexp -nocase {^\s*(okay|(0b)?0+)\s*$} $response]} {
        return "response '$response' from $axi$run"
    }
    return [expr {$failed ? $message : ""}]
}

# Run the DDR transactions of a get_hw_axi_txns pattern on the JTAG-AXI master
# axi, and return "" only when run_hw_axi succeeded and the response read back
# is OKAY, else what was wrong. An RVY design answers DECERR to an access it
# refuses. A caller that queues several transactions queues them at ascending
# addresses, so that a queue which reaches refused memory also ends there.
proc frost_run_ddr_txns {axi pattern property} {
    set status [frost_run_ddr_txn_status $axi $pattern $property]
    return [frost_format_ddr_txn_failure $axi $property $status]
}

# The STATUS.* properties of a JTAG-AXI master, for a message that says what
# this Vivado reports.
proc frost_axi_status {axi} {
    set status {}
    catch {
        set master [get_hw_axis $axi]
        foreach name [list_property $master] {
            if {[string match STATUS.* $name]} {
                lappend status "$name=[get_property $name $master]"
            }
        }
    }
    return [expr {[llength $status] ? [join $status ", "] : "none"}]
}
