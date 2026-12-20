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

set seen {}
foreach line [rows ports] {
    lassign $line dir name c edge
    if {[llength $line] != 4 || $dir ni {input output} || ![dict exists $spec $c] ||
        $edge ni {pos neg} || ![regexp {^[io]_\w+$} $name] || $name in $seen} {error $line}
    lappend seen $name
    set fall [expr {$edge eq "neg" ? "-clock_fall" : ""}]
    foreach bound {min max} {
        puts $x [format {set_%s_delay -%s -clock [get_clocks %s] %s 0.000 [get_ports -regexp {^%s(\[[0-9]+\])*$}]} $dir $bound $c $fall $name]
    }
}
if {![llength $seen]} {error "no samples"}
