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

namespace eval frost_vector_register_ram {}

proc frost_vector_register_ram::check {vector_enabled vlen harts} {
    if {!$vector_enabled} {
        return
    }
    set rams [get_cells -quiet -hierarchical -filter {
        IS_PRIMITIVE && (REF_NAME =~ "RAM*" || REF_NAME =~ "URAM*") && NAME =~ "*/u_vrf/*"
    }]
    if {![llength $rams]} {
        error "Vector register file: no block RAM primitives found under u_vrf in a vector build"
    }

    # vec_engine has two writers, each replicated for five reads. A
    # RAMB36E2 holds 64 data bits with independent byte enables. Count
    # RAMB18E2 equivalents separately in each hart's vector register file.
    set expected_halves [expr {2 * 5 * ($vlen / 32)}]
    set counts [dict create]
    foreach ram $rams {
        set ref [get_property REF_NAME $ram]
        set name [get_property NAME $ram]
        if {![regexp {^(.*/u_vrf)/} $name -> vrf]} {
            error "Vector register file: unexpected RAM path $name"
        }
        switch -- $ref {
            RAMB18E2 {
                dict incr counts $vrf
                set sdp_width 36
            }
            RAMB36E2 {
                dict incr counts $vrf 2
                set sdp_width 72
            }
            default {error "Vector register file RAM $ram has unsupported primitive $ref"}
        }

        # A same-edge read must see the bytes from before the write.
        foreach {property expected} {WRITE_MODE_B READ_FIRST CLOCK_DOMAINS COMMON} {
            set actual [get_property $property $ram]
            if {$actual ne $expected} {
                error "Vector register file RAM $ram has $property='$actual', expected $expected"
            }
        }

        # The E2 primitives select simple dual-port mode via the wide A read
        # or B write port. Allow asymmetric widths.
        set read_width [get_property READ_WIDTH_A $ram]
        set write_width [get_property WRITE_WIDTH_B $ram]
        if {$read_width ne $sdp_width && $write_width ne $sdp_width} {
            error "Vector register file RAM $ram needs simple dual-port mode: READ_WIDTH_A=$read_width, WRITE_WIDTH_B=$write_width, expected $sdp_width on at least one port"
        }

        set clock_nets {}
        foreach clock_pin {CLKARDCLK CLKBWRCLK} {
            set property IS_${clock_pin}_INVERTED
            # Vivado can omit the optional inversion attribute. Its E2
            # primitive default is zero.
            set inverted [get_property -quiet $property $ram]
            if {$inverted ne "" && $inverted ne "1'b0" && ![string is false -strict $inverted]} {
                error "Vector register file RAM $ram has $property='$inverted', expected a non-inverted clock"
            }
            set pin [get_pins -quiet -of_objects $ram -filter "REF_PIN_NAME == $clock_pin"]
            if {[llength $pin] != 1} {
                error "Vector register file RAM $ram must have one $clock_pin pin, found [llength $pin]"
            }
            set net [get_nets -quiet -top_net_of_hierarchical_group -of_objects $pin]
            if {[llength $net] != 1} {
                error "Vector register file RAM $ram must have one net on $clock_pin, found [llength $net]"
            }
            lappend clock_nets [lindex $net 0]
        }
        lassign $clock_nets read_clock write_clock
        if {$read_clock ne $write_clock} {
            error "Vector register file RAM $ram needs the same net on CLKARDCLK and CLKBWRCLK, found '$read_clock' and '$write_clock'"
        }
    }
    if {[dict size $counts] != $harts} {
        error "Vector register file: found [dict size $counts] instances, expected $harts"
    }
    dict for {vrf count} $counts {
        if {$count != $expected_halves} {
            error "Vector register file $vrf has $count RAMB18 equivalents, expected $expected_halves at VLEN $vlen"
        }
    }
    puts "Vector register file: checked read-first common-clock mapping on [llength $rams] block RAMs"
}
