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

# Two input samplers whose paths are reported in reverse order.
set here [file dirname [file dirname [info script]]]
source $here/queries.tcl
source $here/audit.tcl
set samples {{a a_q/D a_q sys pos {}} {b b_q/D b_q sys pos 1'b0}}
proc get_timing_paths {args} {
    lappend ::modes [lindex $args 1]
    return {a_q/D b_q/D}
}
proc get_property {key obj} {
    switch $key {
        NAME - ENDPOINT_PIN {return $obj}
        STARTPOINT_PIN {return [string index $obj 0]}
        STARTPOINT_CLOCK - ENDPOINT_CLOCK {return sys}
        REQUIREMENT {return 3.103}
        INPUT_DELAY {return $::delay}
        SLACK {return 0.125}
        default {error $key}
    }
}
proc report_timing {args} {return $::report}
proc section {start end} {
    return "Slack (MET) : 0.125ns
  Source: $start
  Destination: $end
  Requirement: 3.103ns  (sys rise@3.103ns - sys rise@0.000ns)
  input delay 0.000 1.000
"
}
set a [section a a_q/D]
set b [section b b_q/D]
set report $b$a
set delay 0.000
set modes {}
set log [open io.rpt w]
oq::ioPaths input $samples $log
if {$modes ne "min max"} {error $modes}
foreach report [list $a $a$a "$a[section a b_q/D]" "$b[string map {rise fall} $a]" \
        "$a[string map {{input delay 0.000} {input delay 0.010}} $b]"] {
    if {![catch {oq::ioPaths input $samples $log}]} {error "bad report accepted"}
}
set report $a$b
set delay 0.001
if {![catch {oq::ioPaths input $samples $log}]} {error "nonzero delay"}
close $log
