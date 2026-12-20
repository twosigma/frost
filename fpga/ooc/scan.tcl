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

proc header {f} {
    puts $f "group\tstart\tend\tslack\tlaunch\tcapture\tlevels\tlogic\tnet\tpeak_pins"
}
proc savepath {f key p detail} {
    set row [list $key]
    foreach field {STARTPOINT_PIN ENDPOINT_PIN SLACK STARTPOINT_CLOCK ENDPOINT_CLOCK LOGIC_LEVELS DATAPATH_LOGIC_DELAY DATAPATH_NET_DELAY} {
        lappend row [get_property $field $p]
    }
    set peak -
    if {$detail} {
        set peak 0
        foreach n [get_nets -quiet -of_objects $p] {
            set k [get_property FLAT_PIN_COUNT $n]
            if {$k ne "" && $k > $peak} {set peak $k}
        }
    }
    puts $f [join [linsert $row end $peak] "\t"]
}
