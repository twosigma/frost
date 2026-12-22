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

# Stand-ins for the Vivado commands that vcu118_cdc.tcl and nic_recovery.tcl call.
# Each pin keeps its launch clocks. A datapath-only bound replaces the setup
# requirement and removes the hold path. A false path reports an empty margin.
set case [lindex $argv 0]
proc add_pin {pin launches} {set ::launch($pin) $launches}
proc get_clocks {option pins} {
    return [dict get {
        u_eth1g/u_loop_125_sync/stage_q_reg[0][0]/C pcs u_clock_gen/u_mmcm/CLKOUT1 div4
    } [lindex $pins 0]]
}
proc get_pins {args} {
    if {[lindex $args 0] ne "-hierarchical"} {
        set found {}
        foreach pin [lindex $args 0] {
            if {[info exists ::launch($pin)] || [string match */C $pin] || [string match */CLKOUT1 $pin]} {
                lappend found $pin
            }
        }
        return $found
    }
    set found {}
    foreach {unused pattern} [regexp -all -inline {NAME =~ "([^"]+)"} [lindex $args end]] {
        lappend found {*}[array names ::launch [string map {{[} {\[} {]} {\]}} $pattern]]
    }
    return [lsort -unique $found]
}
proc get_property {name object} {
    if {$name eq "PERIOD"} {return [dict get {pcs 8.0 div4 24.615} $object]}
    return $::property($object,$name)
}
proc set_max_delay {args} {
    puts "bound [dict get $args -datapath_only] [dict get $args -from] [join [dict get $args -to]]"
    if {$::case eq "unbounded"} {return}
    foreach pin [dict get $args -to] {set ::bound([dict get $args -from],$pin) [dict get $args -datapath_only]}
}
proc set_false_path {option pins} {
    puts "false_path [join $pins]"
    foreach pin $pins {set ::cut($pin) 1}
}
proc get_timing_paths {args} {
    if {[lindex $args 0] eq "-quiet"} {set args [lrange $args 1 end]}
    set clock [dict get $args -from]
    set hold [expr {[dict exists $args -delay_type] && [dict get $args -delay_type] eq "min"}]
    set paths {}
    foreach pin [dict get $args -to] {
        if {$clock ni $::launch($pin)} {continue}
        set limited [info exists ::bound($clock,$pin)]
        if {$limited && $hold} {continue}
        set path path[incr ::count]
        set ::property($path,ENDPOINT_PIN) $pin
        set ::property($path,REQUIREMENT) [expr {$limited ? $::bound($clock,$pin) : $hold ? 0.0 : 4.0}]
        set ::property($path,SLACK) [expr {[info exists ::cut($pin)] ? "" : -0.125}]
        lappend paths $path
    }
    return $paths
}
