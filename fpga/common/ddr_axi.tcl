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

# Find the DDR master by cell name, as load_software.tcl does, or else as the
# only full AXI4 master (the BRAM loader is AXI4-Lite). Never probe with a
# write: this script must not disturb memory to find its master.
proc find_ddr_hw_axi {} {
    foreach axi [get_hw_axis] {
        set cell ""
        catch {set cell [get_property CELL_NAME $axi]}
        if {$cell ne "" && [string match "*jtag_axi_ddr*" $cell]} {
            return [get_property NAME $axi]
        }
    }
    set candidates {}
    foreach axi [get_hw_axis] {
        set protocol ""
        catch {set protocol [get_property PROTOCOL $axi]}
        if {[string match -nocase "*full*" $protocol] || [string equal -nocase $protocol AXI4]} {
            lappend candidates [get_property NAME $axi]
        }
    }
    if {[llength $candidates] == 1} {
        return [lindex $candidates 0]
    }
    return ""
}
