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

# Discovery only. Verification reconstructs the expected specification independently.
set x [open shell.xdc {WRONLY CREAT EXCL}]
dict for {clock definition} $spec {
    lassign $definition port period
    if {$period eq "generated"} {
        puts $x {create_generated_clock -name prog -source [get_ports i_clk] -divide_by 4 [get_pins prog_buf/O]}
    } else {
        puts $x [format {create_clock -name %s -period %s [get_ports %s]} $clock $period $port]
    }
    puts $x [format {set_clock_uncertainty -setup -from [get_clocks %s] -to [get_clocks %s] 0.000} $clock $clock]
}
source io.tcl
close $x
read_xdc shell.xdc
