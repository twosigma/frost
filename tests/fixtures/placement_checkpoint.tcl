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


# Checkpoint and report queries used by the placement command trace tests.
proc current_design {} {return design}
proc current_fileset {} {return sources}
proc checkpoint_property {property object} {
    switch -- $property {
        PART {return [expr {$::board_name eq "x3" ? "xcux35-vsva1365-3-e" : "xcvu9p-flga2104-2L-e"}]}
        TOP {return ${::board_name}_frost}
        NAME {return $object}
        default {error "Unexpected property $property on $object"}
    }
}
proc get_property {property object} {return [checkpoint_property $property $object]}
proc get_cells {args} {
    if {[string match *gen_vector_unit* $args]} {
        if {[vcu118_vector_enabled]} {return u_frost_subsystem/gen_vector_unit.u_vec_unit}
        return {}
    }
    return subsystem/u_tomasulo/u_int_rs
}
proc get_pblocks {args} {
    if {[info exists ::env(HOOK_BAD_FLOORPLAN)]} {return pblock_slr2}
    return pblock_vec_slr1
}
proc report_timing_summary {args} {
    trace report_timing_summary {*}$args
    set fh [open [lindex $args end] w]
    puts $fh "WNS(ns) TNS(ns) TNS  Failing Endpoints TNS Total Endpoints WHS(ns) THS(ns) THS Failing Endpoints THS Total Endpoints WPWS(ns) TPWS(ns) TPWS Failing Endpoints TPWS Total Endpoints"
    puts $fh "------- ------- ---------------------- ------------------- ------- ------- --------------------- ------------------- -------- -------- ---------------------- --------------------"
    puts $fh "0.1 0.0 0 10 0.1 0.0 0 10 0.1 0.0 0 10"
    close $fh
}
