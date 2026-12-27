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

# A model of the VCU118 netlist around the cluster memory, with the Vivado
# queries and region commands that vcu118_cluster_slr1.xdc and the cluster
# checks in build_step.tcl use. Reads the constraint file twice, as the opt and
# place steps do, places every cell and runs both checks.
#
# Arguments: the check procedures, the constraint file, the stage count and a case.

lassign $argv checks constraints stages case
# build.py passes the stage count to every step.
set env(FROST_MEMORY_LINK_STAGES) $stages

# Hierarchical cells have an empty reference. Pins are cell/PIN.
array set reference {}
array set cell_pins {}
array set net_of {}
array set net_pins {}
array set region {u_frost_subsystem pblock_slr2}
array set region_slr {pblock_slr2 SLR2 pblock_vec_slr1 SLR1}
array set region_soft {pblock_slr2 1 pblock_vec_slr1 1}
array set placed {}

proc cell {name type args} {
    set ::reference($name) $type
    set scope [file dirname $name]
    while {$scope ne "." && ![info exists ::reference($scope)]} {
        set ::reference($scope) ""
        set scope [file dirname $scope]
    }
    foreach {pin net} $args {
        lappend ::cell_pins($name) $name/$pin
        set ::net_of($name/$pin) $net
        lappend ::net_pins($net) $name/$pin
    }
}
# Move a cell's pin to a net, adding the pin if the cell does not have it.
proc connect {name pin net} {
    set object $name/$pin
    if {[info exists ::net_of($object)]} {
        set old $::net_of($object)
        set ::net_pins($old) [lsearch -all -inline -not -exact $::net_pins($old) $object]
    } else {
        lappend ::cell_pins($name) $object
    }
    set ::net_of($object) $net
    lappend ::net_pins($net) $object
}
# Take a cell's pin off its net, leaving the cell without the pin.
proc disconnect {name pin} {
    set object $name/$pin
    set net $::net_of($object)
    set ::net_pins($net) [lsearch -all -inline -not -exact $::net_pins($net) $object]
    unset ::net_of($object)
    set ::cell_pins($name) [lsearch -all -inline -not -exact $::cell_pins($name) $object]
}
proc remove_cell {name} {
    foreach pin $::cell_pins($name) {
        set net $::net_of($pin)
        set ::net_pins($net) [lsearch -all -inline -not -exact $::net_pins($net) $pin]
        unset ::net_of($pin)
    }
    unset ::cell_pins($name) ::reference($name)
}

# Vivado gives a single object as its name and several as a list.
proc result {objects} {return [expr {[llength $objects] == 1 ? [lindex $objects 0] : $objects}]}
proc arguments {given flags} {
    set parsed {-filter "" -of_objects "" patterns {}}
    for {set index 0} {$index < [llength $given]} {incr index} {
        set argument [lindex $given $index]
        if {$argument in {-filter -of_objects}} {
            dict set parsed $argument [lindex $given [incr index]]
        } elseif {[string index $argument 0] ne "-"} {
            dict lappend parsed patterns $argument
        } elseif {$argument in $flags} {
            dict set parsed $argument 1
        } else {
            error "unexpected option $argument"
        }
    }
    return $parsed
}
proc compare {object property operator pattern} {
    set value [get_property $property $object]
    switch -- $operator {
        == {return [expr {$value eq $pattern}]}
        != {return [expr {$value ne $pattern}]}
        =~ {return [string match $pattern $value]}
        !~ {return [expr {![string match $pattern $value]}]}
    }
}
proc keep {objects filter} {
    if {$filter ne ""} {
        regsub -all {(\w+)\s*(==|!=|=~|!~)\s*("[^"]*"|[^\s()"]+)} $filter {[compare $object \1 \2 \3]} filter
        regsub -all {(!|\m)(IS_\w+)} $filter {\1[get_property \2 $object]} filter
        set objects [lmap object $objects {if $filter {set object} else continue}]
    }
    return [result [lsort -unique $objects]]
}

proc get_property {property objects} {
    return [result [lmap object $objects {
        switch -- $property {
            NAME {set object}
            REF_NAME {set ::reference($object)}
            PBLOCK {region_of $object}
            IS_PRIMITIVE {expr {$::reference($object) ne ""}}
            LOC {expr {$::case eq "boundary_registers" && [string match FD* $::reference($object)] ? "LAGUNA_X0Y0" : "SLICE_X0Y0"}}
            PARENT_CELL {file dirname $object}
            REF_PIN_NAME {file tail $object}
            DIRECTION {expr {[file tail $object] in {O Q} ? "OUT" : "IN"}}
            TYPE {
                set net [get_property PARENT $object]
                expr {$net eq "clock" ? "GLOBAL_CLOCK" : $net eq "vcc" ? "POWER" : "SIGNAL"}
            }
            PARENT {regsub {@.*} $object ""}
            default {error "unexpected property $property"}
        }
    }]]
}
proc get_cells {args} {
    set given [arguments $args {-quiet -hierarchical -regexp}]
    set names [array names ::reference]
    set patterns [dict get $given patterns]
    set objects [dict get $given -of_objects]
    if {[dict exists $given -regexp]} {
        if {![dict exists $given -hierarchical] || [llength $patterns] != 1} {error "unexpected query $args"}
        set names [lsearch -all -inline -regexp $names "^(?:[lindex $patterns 0])\$"]
    } elseif {[llength $patterns]} {
        foreach name $patterns {
            if {![info exists ::reference($name)]} {error "no cell $name"}
        }
        set names $patterns
    } elseif {"-of_objects" in $args} {
        if {[string match X0Y* $objects]} {
            set names [lmap name [array names ::placed] {
                if {$::placed($name) eq "SLR[string index $objects end]"} {set name} else continue
            }]
        } else {
            set names [lmap pin $objects {file dirname $pin}]
        }
    } elseif {![dict exists $given -hierarchical]} {
        error "unexpected query $args"
    }
    return [keep $names [dict get $given -filter]]
}
proc get_pins {args} {
    set given [arguments $args {-quiet -leaf}]
    set pins {}
    foreach object [dict get $given -of_objects] {
        if {[info exists ::net_pins($object)]} {
            if {![dict exists $given -leaf]} {error "net pins need -leaf: $args"}
            lappend pins {*}$::net_pins($object)
        } elseif {[info exists ::cell_pins($object)]} {
            lappend pins {*}$::cell_pins($object)
        } else {
            error "no pins on $object"
        }
    }
    return [keep $pins [dict get $given -filter]]
}
proc get_nets {args} {
    set given [arguments $args {-quiet}]
    if {[llength [dict get $given patterns]]} {
        if {![info exists ::net_pins([dict get $given patterns])]} {error "no net [dict get $given patterns]"}
        return [dict get $given patterns]
    }
    set nets {}
    foreach object [dict get $given -of_objects] {
        if {[info exists ::net_of($object)]} {
            lappend nets $::net_of($object)
        } else {
            # A cell touches the segment of a net at its own hierarchy level.
            foreach pin [get_pins -of_objects $object] {lappend nets $::net_of($pin)@[file dirname $object]}
        }
    }
    return [keep $nets [dict get $given -filter]]
}
proc get_slrs {args} {
    if {![llength $args]} {return {SLR0 SLR1 SLR2}}
    lassign [lsearch -all -inline -not -exact $args -quiet] option object
    if {$option ne "-of_objects"} {error "unexpected query $args"}
    if {![info exists ::net_of($object)]} {return $::placed($object)}
    # A register's data pin has no SLR when a LUT beside it drives the pin.
    if {[file tail $object] eq "D"} {
        foreach pin $::net_pins($::net_of($object)) {
            if {[file tail $pin] eq "O" && $::placed([file dirname $pin]) eq $::placed([file dirname $object])} {return {}}
        }
    }
    return $::placed([file dirname $object])
}
proc get_clock_regions {option slr} {
    if {$option ne "-of_objects"} {error "unexpected query $option"}
    return X0Y[string index $slr end]
}
proc get_pblocks {args} {
    set given [arguments $args {-quiet}]
    if {"-of_objects" in $args} {
        set blocks {}
        foreach cell [dict get $given -of_objects] {
            if {[info exists ::region($cell)] && $::region($cell) ne ""} {lappend blocks $::region($cell)}
        }
        return [result [lsort -unique $blocks]]
    }
    set name [dict get $given patterns]
    if {[info exists ::region_slr($name)]} {return $name}
    if {[dict exists $given -quiet]} {return ""}
    error "no region $name"
}
proc create_pblock {name} {
    if {[info exists ::region_slr($name)]} {error "region $name exists"}
    set ::region_slr($name) ""
    set ::region_soft($name) 1
}
proc resize_pblock {name option slr} {
    if {$option ne "-add" || $slr ni [get_slrs]} {error "unexpected region size $option $slr"}
    set ::region_slr($name) $slr
}
proc set_property {property value name} {
    if {$property ne "IS_SOFT" || $value ne "FALSE"} {error "unexpected property $property $value"}
    set ::region_soft([get_pblocks $name]) 0
}
proc region_of {cell} {
    for {set scope $cell} {$scope ne "."} {set scope [file dirname $scope]} {
        if {[info exists ::region($scope)]} {return $::region($scope)}
    }
    return ""
}
proc add_cells_to_pblock {name cells} {
    if {![llength $cells]} {error "no cells for $name"}
    foreach cell $cells {
        if {[info exists ::region($cell)] && $::region($cell) ni [list "" $name]} {
            error "$cell is in $::region($cell), not free for $name"
        }
        set ::region($cell) $name
    }
}
# Removing a cell that is in a region through a parent takes the parent out of
# the region and assigns the parent's other contents one by one, as Vivado does.
proc remove_cells_from_pblock {name cells} {
    if {![llength $cells]} {error "no cells for $name"}
    foreach cell $cells {
        if {[region_of $cell] ne $name} {continue}
        set path $cell
        while {![info exists ::region($path)]} {
            set scope [file dirname $path]
            foreach other [array names ::reference $scope/*] {
                if {$other ne $path && [file dirname $other] eq $scope && ![info exists ::region($other)]} {
                    lappend siblings $other
                }
            }
            set path $scope
        }
        foreach other [expr {[info exists siblings] ? $siblings : {}}] {set ::region($other) $name}
        unset -nocomplain siblings
        set ::region($path) ""
        set ::region($cell) ""
    }
}

set cpu u_frost_subsystem/frost_processor/cpu_and_memory_subsystem/cpu
set memory $cpu/cluster_memory
set home $memory/gen_coherent_tier.home
set fabric $memory/memory_fabric

# The look-ahead reset loads registers on both sides, which drive the links.
cell $cpu/rst_core_reg FDRE C clock D reset_input Q $cpu/rst_core
cell $cpu/rst_mem_inst_i_1 LUT2 I0 $cpu/rst_core O $cpu/rst_mem
cell $cpu/g_rst_leaves.g_load.rst_leaf_q_reg\[0\] FDSE C clock D $cpu/rst_mem Q $cpu/rst_leaf
for {set leaf 0} {$leaf < 9} {incr leaf} {
    cell $memory/g_rst_leaves.g_load.rst_leaf_q_reg\[$leaf\] FDSE C clock D $cpu/rst_mem Q $memory/rst_leaf_$leaf
}
cell $fabric/state_q_reg FDRE C clock D $fabric/state_next Q $fabric/state R $memory/rst_leaf_8
cell $home/state_q_reg FDRE C clock D $home/state_next Q $home/state R $memory/rst_leaf_0

# Every link's reset is a leaf register of the tile (cpu_top) or, for the down
# links, of the cluster memory.
set leaf_index {
    d 1 c 2 r 3 w 4 p 5 g 6 u 7 line_d 8 line_c 9 line_g 10 line_u 11 wa 12
    fatal_in 13 fatal_out 14 events 15 dma_req 16 dma_resp 17
}
proc leaf_reset {name} {
    set leaf [dict get $::leaf_index $name]
    cell $::cpu/g_rst_leaves.g_load.rst_leaf_q_reg\[$leaf\] FDSE C clock D $::cpu/rst_mem Q $::cpu/rst_leaf_$leaf
    return $::cpu/rst_leaf_$leaf
}

# One link: registers on both sides, with the reset in a LUT on alternate
# links and on the register's own reset pin on the others.
proc link {path sender receiver stages reset_in_lut reset} {
    set last [expr {$stages - 1}]
    set tail_name [file tail $path]
    set one_credit [expr {$tail_name eq "link_p"}]
    set always_kind [expr {$tail_name in {link_r link_g link_u link_wa link_line_g link_line_u link_fatal_in link_fatal_out link_dma_resp link_down_resp}}]
    set controls [expr {$always_kind ? [list valid $sender $receiver] : [list valid $sender $receiver return $receiver $sender]}]
    foreach {name at from} $controls {
        set logic $at/[file tail $path]_$name
        cell ${logic}_reg FDRE C clock D ${logic}_next Q $logic
        if {$one_credit && $name eq "valid"} {
            set stage0_scope gen_stages.
        } else {
            set stage0_scope ""
        }
        cell $path/${stage0_scope}${name}_q\[0\]_i_1 LUT2 I0 $logic I1 $reset O $path/${name}_next
        cell $path/${stage0_scope}${name}_q_reg\[0\] FDRE C clock D $path/${name}_next Q $path/${name}_0
        for {set stage 1} {$stage < $stages} {incr stage} {
            set before $path/${name}_[expr {$stage - 1}]
            if {$one_credit && $name eq "return"} {
                set stage_scope gen_return\[$stage\].
            } elseif {$one_credit && $stage == $last} {
                set stage_scope gen_stages.
            } elseif {$one_credit} {
                set stage_scope gen_middle\[$stage\].
            } else {
                set stage_scope gen_stage\[$stage\].
            }
            set register $path/${stage_scope}${name}_q_reg\[$stage\]
            if {$reset_in_lut} {
                cell $path/${stage_scope}${name}_q\[$stage\]_i_1 LUT2 I0 $before I1 $reset O $path/${name}_${stage}_next
                cell $register FDRE C clock D $path/${name}_${stage}_next Q $path/${name}_$stage
            } else {
                cell $register FDRE C clock D $before Q $path/${name}_$stage R $reset
            }
        }
        cell $from/[file tail $path]_${name}_i_1 LUT2 I0 $path/${name}_$last O $from/[file tail $path]_${name}_used
        cell $from/[file tail $path]_${name}_used_reg FDRE C clock D $from/[file tail $path]_${name}_used
    }
    if {!$always_kind} {
        cell $path/credits_q_reg\[0\] FDRE C clock D $path/return_$last Q $path/credits
    }
    cell $path/count_q_reg\[0\] FDRE C clock D $path/valid_$last Q $path/count
    if {[file tail $path] eq "link_fatal_in"} {return}
    for {set bit 0} {$bit < 2} {incr bit} {
        cell $sender/[file tail $path]_data_reg\[$bit\] FDRE C clock Q $path/payload_in_$bit
        set before $path/payload_in_$bit
        for {set stage 0} {$stage < $stages} {incr stage} {
            # One vector holds every stage: bit 0 of stage 1 has index 2.
            set index [expr {2 * $stage + $bit}]
            if {$one_credit && ($stage == 0 || $stage == $last)} {
                set payload_scope gen_stages.
            } elseif {$one_credit} {
                set payload_scope gen_middle\[$stage\].
            } elseif {$stage == 0} {
                set payload_scope ""
            } else {
                set payload_scope gen_stage\[$stage\].
            }
            cell $path/${payload_scope}payload_q_reg\[$index\] FDRE C clock D $before Q $path/payload_$index
            set before $path/payload_$index
        }
        cell $path/buffer_q_reg\[$bit\] FDRE C clock D $before Q $path/buffer_$bit
        cell $receiver/[file tail $path]_data_i_$bit LUT3 I0 $before I1 $path/buffer_$bit I2 $path/count O $receiver/[file tail $path]_data_$bit
    }
}
# The event link. The home sends a sample every cycle, so its valid input is
# tied high, and the hart counts an event only with a valid sample. Synthesis
# can fold the valid bits away. Most cases model two bits of the payload.
proc events_link {path sender receiver stages reset folded bits} {
    set valid vcc
    if {!$folded} {
        for {set stage 0} {$stage < $stages} {incr stage} {
            if {$stage} {
                set register $path/gen_stage\[$stage\].valid_q_reg\[$stage\]
            } else {
                set register $path/valid_q_reg\[0\]
            }
            cell $register FDRE C clock D $valid R $reset Q $path/valid_$stage
            set valid $path/valid_$stage
        }
    }
    for {set bit 0} {$bit < $bits} {incr bit} {
        cell $sender/[file tail $path]_data_reg\[$bit\] FDRE C clock Q $path/payload_in_$bit
        set before $path/payload_in_$bit
        for {set stage 0} {$stage < $stages} {incr stage} {
            set index [expr {$bits * $stage + $bit}]
            if {$stage} {
                set register $path/gen_stage\[$stage\].payload_q_reg\[$index\]
            } else {
                set register $path/payload_q_reg\[$index\]
            }
            cell $register FDRE C clock D $before Q $path/payload_$index
            set before $path/payload_$index
        }
        if {$folded} {
            cell $receiver/[file tail $path]_count_reg\[$bit\] FDRE C clock D $before
        } else {
            cell $receiver/[file tail $path]_data_i_$bit LUT2 I0 $before I1 $valid O $receiver/[file tail $path]_data_$bit
            cell $receiver/[file tail $path]_count_reg\[$bit\] FDRE C clock D $receiver/[file tail $path]_data_$bit
        }
    }
}
# Stage 1 bit 0 of the event payload loads a local register and bit 1 loads
# bit 0, so the only step between payload registers stays within stage 1.
proc same_stage_event {} {
    set link $::cpu/link_events
    connect $link/gen_stage\[1\].payload_q_reg\[2\] D $::home/state
    connect $link/gen_stage\[1\].payload_q_reg\[3\] D $link/payload_2
}
# With three stages, each stage 2 bit loads its stage 0 bit and stage 1 loads a
# local register.
proc skipped_event_stage {} {
    set link $::cpu/link_events
    foreach {first middle last} {0 2 4 1 3 5} {
        connect $link/gen_stage\[1\].payload_q_reg\[$middle\] D $::home/state
        connect $link/gen_stage\[2\].payload_q_reg\[$last\] D $link/payload_$first
    }
}
# With three stages, stage 1 loads a local register, so only the step from
# stage 1 into stage 2 crosses.
proc disconnected_event_stage {} {
    foreach index {2 3} {
        connect $::cpu/link_events/gen_stage\[1\].payload_q_reg\[$index\] D $::home/state
    }
}
# Only the L2 fill event, bit 44 of the 45-bit event vector, is left in each
# stage.
proc fill_bit_only {} {
    set link $::cpu/link_events
    foreach name [array names ::reference $link/*payload_q_reg*] {remove_cell $name}
    foreach bit {0 1} {remove_cell $::cpu/hart_group/link_events_count_reg\[$bit\]}
    set before $link/payload_in_0
    for {set stage 0} {$stage < $::stages} {incr stage} {
        set index [expr {45 * $stage + 44}]
        cell $link/gen_always.payload_q_reg\[$index\] FDRE C clock D $before Q $link/payload_$index
        set before $link/payload_$index
    }
    cell $::cpu/hart_group/link_events_count_reg\[0\] FDRE C clock D $before
}
# A register on the output of link_d's receive LUT that gates a count register.
proc monitor {name} {
    cell $name FDRE C clock D $::cpu/link_d/valid_1_next Q $::cpu/link_d/monitor
    connect $::cpu/link_d/count_q_reg\[0\] CE $::cpu/link_d/monitor
}
# The same, with an enable of its own.
proc enabled_monitor {name} {
    monitor $name
    connect $name CE $::home/state
}
# A register named as a copy of link_c's stage 0 loads other data and feeds
# stage 1.
proc sender_replica_only {} {
    cell $::cpu/link_c/valid_q_reg\[0\]_replica FDRE C clock D $::cpu/hart_group/link_c_valid \
        Q $::cpu/link_c/valid_0_copy
    connect $::cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] D $::cpu/link_c/valid_0_copy
}
proc rename_event_bit45 {prefix} {
    set p $::cpu/link_events
    set n $p/gen_stage\[1\].payload_q_reg\[45\]
    set other $p/${prefix}payload_q_reg\[45\]
    if {[info exists ::placed($n)] && $n ne $other} {
        set ::placed($other) $::placed($n)
        unset ::placed($n)
    }
    remove_cell $n
    cell $other FDRE C clock D $p/payload_0 Q $p/payload_45
}
set folded_events {
    events_folded events_folded_no_hop same_stage_event skipped_event_stage
    disconnected_event_stage same_stage_event_after_floorplan
    skipped_event_stage_after_floorplan reversed_events swapped_event_sides
    replicated_event_stage events_full_width events_narrower_than_the_rtl
    fill_event_only fill_event_without_first_stage pruned_event_stage
    truncated_event_stages same_stage_event_beside_control wider_event_stage
    events_missing_start_gen_one_stage events_missing_start_gen_stage0
    events_missing_start_gen_middle0 events_missing_start_monitor_valid
    event_bit45_gen_stage0 event_bit45_gen_stage2 event_bit45_gen_stage3
    event_bit45_gen_middle1 event_bit45_gen_stage0_after_floorplan
    event_bit45_gen_stage_neg1 event_bit45_gen_stage_neg1_after_floorplan
    event_bit45_always_stage_neg1 event_bit45_always_stage_neg1_after_floorplan
    event_bit45_stage0_genblk1 event_bit45_stage0_genblk1_after_floorplan
    event_bit45_stage1_stage3 event_bit45_stage1_stage3_after_floorplan
    event_bit45_gen_wires event_bit45_gen_wires_after_floorplan
    event_bit45_gen_invalid event_bit45_gen_invalid_after_floorplan
    event_bit45_monitor_dot event_bit45_monitor_slash
    event_top_monitor_only event_top_nested_replica_only event_top_replica_only
    kind0_return_lut kind0_bare_return_lut
}
set event_bits [expr {$case in {events_full_width event_bit45_gen_stage0 event_bit45_gen_stage2 event_bit45_gen_stage3 event_bit45_gen_middle1 event_bit45_gen_stage0_after_floorplan event_bit45_gen_stage_neg1 event_bit45_gen_stage_neg1_after_floorplan event_bit45_always_stage_neg1 event_bit45_always_stage_neg1_after_floorplan event_bit45_stage0_genblk1 event_bit45_stage0_genblk1_after_floorplan event_bit45_stage1_stage3 event_bit45_stage1_stage3_after_floorplan event_bit45_gen_wires event_bit45_gen_wires_after_floorplan event_bit45_gen_invalid event_bit45_gen_invalid_after_floorplan event_bit45_monitor_dot event_bit45_monitor_slash event_top_monitor_only event_top_nested_replica_only event_top_replica_only kind0_return_lut kind0_bare_return_lut} ? 45 : 2}]
set order 0
foreach name {d c r w line_d line_c fatal_in dma_req} {
    link $cpu/link_$name $cpu/hart_group $home $stages [expr {[incr order] % 2}] [leaf_reset $name]
}
foreach name {p g u wa line_g line_u fatal_out dma_resp} {
    link $cpu/link_$name $home $cpu/hart_group $stages [expr {[incr order] % 2}] [leaf_reset $name]
}
link $memory/link_down_req $home $fabric $stages 1 $memory/rst_leaf_6
link $memory/link_down_resp $fabric $home $stages 0 $memory/rst_leaf_7
events_link $cpu/link_events $home $cpu/hart_group $stages [leaf_reset events] \
    [expr {$case in $folded_events}] $event_bits

switch -- $case {
    registered - boundary_registers - events_folded - events_folded_no_hop {}
    swapped_event_sides - reversed_events - same_stage_event_after_floorplan -
    cluster_cell_outside - fabric_cell_outside -
    event_bit45_gen_stage0_after_floorplan -
    event_bit45_gen_stage_neg1_after_floorplan -
    event_bit45_always_stage_neg1_after_floorplan -
    event_bit45_stage0_genblk1_after_floorplan -
    event_bit45_stage1_stage3_after_floorplan -
    event_bit45_gen_wires_after_floorplan -
    event_bit45_gen_invalid_after_floorplan -
    skipped_event_stage_after_floorplan {}
    events_full_width - events_narrower_than_the_rtl {}
    fabric_lut_into_link {
        # Synthesis can put the LUT that drives a link's first register in the
        # block that sends to the link.
        remove_cell $memory/link_down_resp/valid_q\[0\]_i_1
        cell $fabric/valid_q\[0\]_i_1 LUT2 I0 $fabric/link_down_resp_valid I1 $memory/rst_leaf_7 \
            O $memory/link_down_resp/valid_next
    }
    same_stage_event {same_stage_event}
    skipped_event_stage {skipped_event_stage}
    disconnected_event_stage {disconnected_event_stage}
    pruned_event_stage {
        # Stage 0 of bit 0, which nothing loads then, is optimized away. Bit 0
        # still crosses from stage 1 into stage 2.
        disconnected_event_stage
        remove_cell $cpu/link_events/payload_q_reg\[0\]
    }
    fill_event_only {fill_bit_only}
    fill_event_without_first_stage {
        fill_bit_only
        connect $cpu/link_events/gen_always.payload_q_reg\[89\] D $home/state
        remove_cell $cpu/link_events/gen_always.payload_q_reg\[44\]
    }
    wider_event_stage {
        # Stage 0 of a four-bit vector, bits 0 and 1 feeding bits 2 and 3. The
        # indexes read as two stages of two bits, but every block says stage 0.
        set link $cpu/link_events
        foreach {bit index} {0 2 1 3} {
            remove_cell $link/gen_stage\[1\].payload_q_reg\[$index\]
            cell $link/gen_stage\[0\].payload_q_reg\[$index\] FDRE C clock D $link/payload_$bit \
                Q $link/payload_$index
        }
    }
    truncated_event_stages {
        # Only stage 0 is left, and bit 0 feeds bit 1. Read alone, these two
        # registers look like two stages of one bit.
        set link $cpu/link_events
        foreach index {2 3} {remove_cell $link/gen_stage\[1\].payload_q_reg\[$index\]}
        connect $link/payload_q_reg\[1\] D $link/payload_0
        connect $cpu/hart_group/link_events_count_reg\[0\] D $link/payload_1
        remove_cell $cpu/hart_group/link_events_count_reg\[1\]
    }
    same_stage_event_beside_control {
        # Two control registers of another block, one on each side.
        same_stage_event
        set link $cpu/link_events
        cell $link/monitor.credits_q_reg\[0\] FDRE C clock D $home/state Q $link/probe
        cell $link/monitor.count_q_reg\[0\] FDRE C clock D $link/probe Q $link/counted
        connect $cpu/hart_group/link_events_count_reg\[1\] CE $link/counted
    }
    valid_without_first_stage {
        # link_c's first valid stage is gone, so the next takes the hart's bit.
        remove_cell $cpu/link_c/valid_q_reg\[0\]
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] D $cpu/hart_group/link_c_valid
    }
    monitor_in_stage_block {enabled_monitor $cpu/link_d/gen_stage\[2\].valid_q_reg\[1\]}
    monitor_in_return_block {enabled_monitor $cpu/link_d/gen_return\[1\].valid_q_reg\[1\]}
    monitor_in_kind_block {enabled_monitor $cpu/link_d/gen_credit.valid_q_reg\[1\]}
    monitor_named_as_a_copy {enabled_monitor $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\]_monitor}
    monitor_nested_reg_suffix {enabled_monitor $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\]_monitor_q_reg\[0\]}
    monitor_nested_reg_replica_suffix {enabled_monitor $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\]_monitor_q_reg\[0\]_replica1}
    sole_receiver_gen_middle {
        set p $cpu/link_d
        remove_cell $p/gen_stage\[1\].valid_q_reg\[1\]
        connect $home/link_d_valid_i_1 I0 $home/state
        connect $p/count_q_reg\[0\] D $home/state
        enabled_monitor $p/gen_middle\[1\].valid_q_reg\[1\]
    }
    sole_receiver_gen_one_stage {
        set p $cpu/link_d
        remove_cell $p/gen_stage\[1\].valid_q_reg\[1\]
        connect $home/link_d_valid_i_1 I0 $home/state
        connect $p/count_q_reg\[0\] D $home/state
        enabled_monitor $p/gen_one_stage.valid_q_reg\[1\]
    }
    sole_direct_monitor {
        set p $cpu/link_c
        remove_cell $p/gen_stage\[1\].valid_q_reg\[1\]
        connect $home/link_c_valid_i_1 I0 $home/state
        connect $p/count_q_reg\[0\] D $home/state
        cell $p/gen_stage\[1\].valid_q_reg\[1\]_monitor FDRE C clock D $p/valid_0 CE $home/state Q $p/monitor
        connect $p/count_q_reg\[0\] CE $p/monitor
    }
    sole_direct_replica1 {
        set p $cpu/link_c
        remove_cell $p/gen_stage\[1\].valid_q_reg\[1\]
        connect $home/link_c_valid_i_1 I0 $home/state
        connect $p/count_q_reg\[0\] D $home/state
        cell $p/gen_stage\[1\].valid_q_reg\[1\]_replica1 FDRE C clock D $p/valid_0 CE $home/state Q $p/monitor
        connect $p/count_q_reg\[0\] CE $p/monitor
    }
    sole_direct_replica_1 {
        set p $cpu/link_c
        remove_cell $p/gen_stage\[1\].valid_q_reg\[1\]
        connect $home/link_c_valid_i_1 I0 $home/state
        connect $p/count_q_reg\[0\] D $home/state
        cell $p/gen_stage\[1\].valid_q_reg\[1\]_replica_1 FDRE C clock D $p/valid_0 CE $home/state Q $p/monitor
        connect $p/count_q_reg\[0\] CE $p/monitor
    }
    events_missing_start_gen_one_stage {
        fill_bit_only
        connect $cpu/link_events/gen_always.payload_q_reg\[89\] D $home/state
        remove_cell $cpu/link_events/gen_always.payload_q_reg\[44\]
        set p $cpu/link_events
        cell $p/gen_one_stage.valid_q_reg\[0\] FDRE C clock D $home/state Q $p/aux0
        cell $p/gen_one_stage.valid_q_reg\[1\] FDRE C clock D $p/aux0 Q $p/aux1
        connect $cpu/hart_group/link_events_count_reg\[0\] CE $p/aux1
    }
    events_missing_start_gen_stage0 {
        fill_bit_only
        connect $cpu/link_events/gen_always.payload_q_reg\[89\] D $home/state
        remove_cell $cpu/link_events/gen_always.payload_q_reg\[44\]
        set p $cpu/link_events
        cell $p/gen_stage\[0\].valid_q_reg\[0\] FDRE C clock D $home/state Q $p/aux0
        cell $p/gen_stage\[1\].valid_q_reg\[1\] FDRE C clock D $p/aux0 Q $p/aux1
        connect $cpu/hart_group/link_events_count_reg\[0\] CE $p/aux1
    }
    events_missing_start_gen_middle0 {
        fill_bit_only
        connect $cpu/link_events/gen_always.payload_q_reg\[89\] D $home/state
        remove_cell $cpu/link_events/gen_always.payload_q_reg\[44\]
        set p $cpu/link_events
        cell $p/gen_middle\[0\].valid_q_reg\[0\] FDRE C clock D $home/state Q $p/aux0
        cell $p/gen_middle\[1\].valid_q_reg\[1\] FDRE C clock D $p/aux0 Q $p/aux1
        connect $cpu/hart_group/link_events_count_reg\[0\] CE $p/aux1
    }
    events_missing_start_monitor_valid {
        fill_bit_only
        connect $cpu/link_events/gen_always.payload_q_reg\[89\] D $home/state
        remove_cell $cpu/link_events/gen_always.payload_q_reg\[44\]
        set p $cpu/link_events
        cell $p/gen_always.valid_q_reg\[0\]_monitor FDRE C clock D $home/state Q $p/aux0
        cell $p/gen_always.valid_q_reg\[1\]_monitor FDRE C clock D $p/aux0 Q $p/aux1
        connect $cpu/hart_group/link_events_count_reg\[0\] CE $p/aux1
    }
    event_bit45_gen_stage0 {
        set p $cpu/link_events
        remove_cell $p/gen_stage\[1\].payload_q_reg\[45\]
        cell $p/gen_stage\[0\].payload_q_reg\[45\] FDRE C clock D $p/payload_0 Q $p/payload_45
    }
    event_bit45_gen_stage2 {
        set p $cpu/link_events
        remove_cell $p/gen_stage\[1\].payload_q_reg\[45\]
        cell $p/gen_stage\[2\].payload_q_reg\[45\] FDRE C clock D $p/payload_0 Q $p/payload_45
    }
    event_bit45_gen_stage3 {
        set p $cpu/link_events
        remove_cell $p/gen_stage\[1\].payload_q_reg\[45\]
        cell $p/gen_stage\[3\].payload_q_reg\[45\] FDRE C clock D $p/payload_0 Q $p/payload_45
    }
    event_bit45_gen_middle1 {
        rename_event_bit45 {gen_middle[1].}
    }
    event_bit45_gen_stage_neg1 {rename_event_bit45 {gen_stage[-1].}}
    event_bit45_always_stage_neg1 {rename_event_bit45 {gen_always.gen_stage[-1].}}
    event_bit45_stage0_genblk1 {rename_event_bit45 {gen_stage[0].genblk1.}}
    event_bit45_stage1_stage3 {rename_event_bit45 {gen_stage[1].gen_stage[3].}}
    event_bit45_gen_wires {rename_event_bit45 {gen_wires.}}
    event_bit45_gen_invalid {rename_event_bit45 {gen_invalid.}}
    event_bit45_monitor_dot {
        set p $cpu/link_events
        cell $p/monitor.payload_q_reg\[45\] FDRE C clock D $p/payload_0 Q $p/probe
    }
    event_bit45_monitor_slash {
        set p $cpu/link_events
        cell $p/monitor/payload_q_reg\[45\] FDRE C clock D $p/payload_0 Q $p/probe
    }
    event_bit45_gen_stage0_after_floorplan {}
    event_top_monitor_only {
        set p $cpu/link_events
        set top [expr {45 * $stages - 1}]
        set s [expr {$stages - 1}]
        remove_cell $p/gen_stage\[$s\].payload_q_reg\[$top\]
        remove_cell $cpu/hart_group/link_events_count_reg\[44\]
        cell $p/gen_stage\[$s\].payload_q_reg\[$top\]_monitor FDRE C clock D $home/state Q $p/aux
        connect $home/state_q_reg CE $p/aux
    }
    event_top_nested_replica_only {
        set p $cpu/link_events
        set top [expr {45 * $stages - 1}]
        set s [expr {$stages - 1}]
        remove_cell $p/gen_stage\[$s\].payload_q_reg\[$top\]
        remove_cell $cpu/hart_group/link_events_count_reg\[44\]
        cell $p/gen_stage\[$s\].payload_q_reg\[$top\]_monitor_q_reg\[0\]_replica1 FDRE C clock D $home/state Q $p/aux
        connect $home/state_q_reg CE $p/aux
    }
    event_top_replica_only {
        set p $cpu/link_events
        set top [expr {45 * $stages - 1}]
        set s [expr {$stages - 1}]
        remove_cell $p/gen_stage\[$s\].payload_q_reg\[$top\]
        cell $p/gen_stage\[$s\].payload_q_reg\[$top\]_replica1 FDRE C clock D $p/payload_44 Q $p/payload_$top
    }
    kind0_return_lut {
        set p $cpu/link_events
        cell $p/return_q_reg\[0\] FDRE C clock D $cpu/rst_core Q $p/aux0
        cell $p/aux_gate LUT2 I0 $p/aux0 I1 $home/state O $p/gated
        cell $p/gen_stage\[1\].return_q_reg\[1\] FDRE C clock D $p/gated CE $home/state Q $p/aux1
        connect $home/state_q_reg CE $p/aux1
    }
    kind0_bare_return_lut {
        set p $cpu/link_events
        cell $p/return_q_reg\[0\] FDRE C clock D $cpu/rst_core Q $p/aux0
        cell $p/aux_gate LUT2 I0 $p/aux0 I1 $home/state O $p/gated
        cell $p/return_q_reg\[1\] FDRE C clock D $p/gated CE $home/state Q $p/aux1
        connect $home/state_q_reg CE $p/aux1
    }
    sole_return_sender_monitor {
        set p $cpu/link_d
        remove_cell $p/return_q_reg\[0\]
        cell $p/return_q_reg\[0\]_monitor FDRE C clock D $home/state CE $home/state Q $p/return_0
    }
    sole_return_sender_nested_replica {
        set p $cpu/link_d
        remove_cell $p/return_q_reg\[0\]
        cell $p/return_q_reg\[0\]_monitor_q_reg\[0\]_replica1 FDRE C clock D $home/state CE $home/state Q $p/return_0
    }
    return_sender_copy_mismatch {
        set p $cpu/link_d
        cell $p/return_q_reg\[0\]_monitor FDRE C clock D $home/state Q $p/return_0_mon
        connect $home/state_q_reg CE $p/return_0_mon
    }
    sender_copies_without_data {
        sender_replica_only
        disconnect $cpu/link_c/valid_q_reg\[0\] D
        disconnect $cpu/link_c/valid_q_reg\[0\]_replica D
    }
    sender_copy_of_constant {
        # Nothing drives the data of stage 0 or of its copy.
        sender_replica_only
        connect $cpu/link_c/valid_q_reg\[0\] D reset_input
        connect $cpu/link_c/valid_q_reg\[0\]_replica D vcc
    }
    receiver_copy_suffix {
        # A copy of link_c's stage 1, named without an underscore before its
        # number, loads other data and feeds the home.
        cell $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\]_replica1 FDRE C clock D $home/state \
            Q $cpu/link_c/local
        connect $home/link_c_valid_i_1 I0 $cpu/link_c/local
    }
    extra_monitor_load {
        monitor $cpu/link_d/monitor.valid_q_reg\[1\]
    }
    monitor_only {
        # Stage 1 loads a local register, and the receive LUT feeds only the
        # monitor.
        connect $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\] D $home/state
        monitor $cpu/link_d/monitor.valid_q_reg\[1\]
    }
    nested_monitor {
        connect $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\] D $home/state
        monitor $cpu/link_d/monitor/valid_q_reg\[1\]
    }
    replica_only {
        # A copy of stage 1 takes the receive LUT and stage 1 itself does not.
        connect $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\] D $home/state
        monitor $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\]_replica
    }
    sender_replica_only {sender_replica_only}
    replicated_stage {
        # Physical optimization copies stage registers, and each copy takes the
        # data of the register it copies.
        set link $cpu/link_d
        cell $link/valid_q_reg\[0\]_replica FDRE C clock D $link/valid_next Q $link/valid_0_copy
        connect $link/gen_stage\[1\].valid_q\[1\]_i_1 I0 $link/valid_0_copy
        cell $link/gen_stage\[1\].valid_q_reg\[1\]_replica FDRE C clock D $link/valid_1_next \
            Q $link/valid_1_copy
        connect $link/count_q_reg\[0\] D $link/valid_1_copy
        cell $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\]_rep__0 FDRE C clock D $cpu/link_c/valid_0 \
            Q $cpu/link_c/valid_1_copy R $cpu/rst_leaf_2
        cell $link/gen_stage\[1\].valid_q_reg\[1\]_replica1 FDRE C clock D $link/valid_1_next \
            Q $link/valid_1_other
    }
    replicated_event_stage {
        cell $cpu/link_events/gen_stage\[1\].payload_q_reg\[2\]_replica FDRE C clock \
            D $cpu/link_events/payload_0 Q $cpu/link_events/payload_2_copy
        connect $cpu/hart_group/link_events_count_reg\[0\] D $cpu/link_events/payload_2_copy
    }
    reverse_valid {
        # With three stages, the home reads stage 1, which loads a local
        # register. Stage 2 moves to the sending side after placement.
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] D $home/state
        connect $home/link_c_valid_i_1 I0 $cpu/link_c/valid_1
    }
    replicated_leaf {
        # Physical optimization copies a reset leaf to serve far loads.
        cell $cpu/g_rst_leaves.g_load.rst_leaf_q_reg\[1\]_replica FDSE C clock D $cpu/rst_mem Q $cpu/rst_leaf_1_replica
        cell $cpu/g_rst_leaves.g_load.rst_leaf_q_reg\[2\]_rep__0 FDSE C clock D $cpu/rst_mem Q $cpu/rst_leaf_2_rep
        connect $cpu/link_d/gen_stage\[1\].valid_q\[1\]_i_1 I1 $cpu/rst_leaf_1_replica
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] R $cpu/rst_leaf_2_rep
    }
    counter_enable {
        # link_d's receive LUT drives a counter enable, and the next stage
        # loads a local register instead.
        connect $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\] D $home/state
        connect $cpu/link_d/count_q_reg\[0\] CE $cpu/link_d/valid_1_next
    }
    credit_gate {
        # Logic beside the receiver takes the sender's credit count.
        cell $home/gate LUT2 I0 $cpu/link_d/credits I1 $home/state O $home/gate_out
        connect $cpu/link_d/count_q_reg\[0\] CE $home/gate_out
    }
    enable_instead_of_data {
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] D vcc
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] CE $cpu/link_c/valid_0
    }
    enable_beside_data {
        connect $cpu/link_c/count_q_reg\[0\] CE $cpu/link_c/valid_0
    }
    link_bit_into_cluster_enable {
        connect $home/state_q_reg CE $cpu/link_d/valid_0
    }
    cluster_bit_into_link_enable {
        connect $cpu/link_c/valid_q_reg\[0\] CE $home/state
    }
    lut_drives_stage_enable {
        connect $cpu/link_d/gen_stage\[1\].valid_q_reg\[1\] CE $cpu/link_d/valid_1_next
    }
    payload_gate {
        # A payload bit must not pass through logic beside its next register,
        # although the bit's index is one below the register's.
        cell $home/gate LUT2 I0 $cpu/link_c/payload_1 I1 $home/state O $home/gate_out
        connect $cpu/link_c/gen_stage\[1\].payload_q_reg\[2\] D $home/gate_out
    }
    hop_into_counter {
        connect $cpu/link_c/count_q_reg\[0\] D $cpu/link_c/valid_0
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] D $home/state
    }
    lut_shared_between_links {
        connect $cpu/link_c/gen_stage\[1\].valid_q_reg\[1\] D $cpu/link_d/valid_1_next
    }
    skipped_stage {
        # A receive LUT must feed the next stage only, not a later one.
        connect $cpu/link_d/gen_stage\[2\].valid_q_reg\[2\] D $cpu/link_d/valid_1_next
    }
    events_valid_broken {
        # The valid bit does not cross, although the payload does.
        cell $cpu/hart_group/local_reg FDRE C clock D reset_input Q $cpu/hart_group/local
        connect $cpu/link_events/gen_stage\[1\].valid_q_reg\[1\] D $cpu/hart_group/local
    }
    missing_events {
        foreach name [array names reference $cpu/link_events/*] {remove_cell $name}
    }
    named_reset_logic {
        cell $fabric/data_rst_leaf_q_reg_i_1 LUT2 I0 $fabric/state O $memory/alias_drain
        cell $home/admit_i_1 LUT2 I0 $memory/alias_drain O $home/admit
    }
    named_reset_sink {
        cell $fabric/alias_drain_i_1 LUT2 I0 $fabric/state O $memory/alias_drain
        cell $home/data_rst_leaf_q_reg_i_1 LUT2 I0 $memory/alias_drain O $home/admit
    }
    named_reset_register {
        cell $fabric/data_rst_leaf_q_reg\[0\] FDRE C clock D $fabric/state Q $memory/alias_drain
        cell $home/admit_i_1 LUT2 I0 $memory/alias_drain O $home/admit
    }
    leaf_named_logic {
        # Only a register can be a reset leaf, whatever its name.
        cell $fabric/g_rst_leaves.g_load.rst_leaf_q_reg\[0\] LUT2 I0 $fabric/state O $memory/alias_drain
        cell $home/admit_i_1 LUT2 I0 $memory/alias_drain O $home/admit
    }
    reset_into_register {
        connect $home/state_q_reg D $cpu/rst_mem
    }
    reset_into_leaf_enable {
        connect $memory/g_rst_leaves.g_load.rst_leaf_q_reg\[1\] CE $cpu/rst_mem
    }
    reset_into_logic {
        # The look-ahead reset must not feed other logic across the boundary.
        cell $home/early_reset_i_1 LUT2 I0 $cpu/rst_mem O $home/early_reset
    }
    merged_payload {
        # The hart and line grants carry the same payload.
        foreach name [array names reference $cpu/link_line_g/*payload_q_reg*] {remove_cell $name}
    }
    vector {
        cell $cpu/hart_group/gen_vector_unit.u_vec_unit/result_i_1 LUT2 I0 $cpu/rst_core O $cpu/vector_result
        cell $cpu/hart_group/writeback_i_1 LUT2 I0 $cpu/vector_result O $cpu/writeback
        set region($cpu/hart_group/gen_vector_unit.u_vec_unit) pblock_vec_slr1
    }
    shift_register {
        remove_cell $cpu/link_d/gen_stage\[1\].payload_q_reg\[2\]
        cell $cpu/link_d/gen_stage\[1\].payload_q_reg\[2\]_srl2 SRL16E CLK clock D $cpu/link_d/payload_0 Q $cpu/link_d/payload_2
    }
    payload_logic {
        # A payload stage must feed the next one directly.
        remove_cell $cpu/link_g/gen_stage\[1\].payload_q_reg\[2\]
        cell $cpu/link_g/payload_i_1 LUT2 I0 $cpu/link_g/payload_0 O $cpu/link_g/payload_2
    }
    unregistered {
        cell $fabric/alias_drain_i_1 LUT2 I0 $fabric/state O $memory/alias_drain
        cell $home/admit_i_1 LUT2 I0 $memory/alias_drain O $home/admit
    }
    shared_reset_logic {
        # The reset LUT of the valid hop also feeds the home.
        cell $home/early_i_1 LUT2 I0 $cpu/link_d/valid_1_next O $home/early
    }
    buffered_reset {
        # Placement can move a high-fanout reset onto a global buffer.
        connect $cpu/g_rst_leaves.g_load.rst_leaf_q_reg\[1\] Q $cpu/link_d_reset_leaf
        cell $cpu/reset_buffer BUFGCE I $cpu/link_d_reset_leaf O $cpu/rst_leaf_1
    }
    no_line_client {
        foreach name {d c g u} {
            foreach cell [array names reference $cpu/link_line_$name/*] {remove_cell $cell}
        }
    }
    missing_link {
        foreach name [array names reference $cpu/link_wa/*] {remove_cell $name}
    }
    unassigned_register {
        cell $cpu/link_c/skid_q_reg FDRE C clock D $cpu/link_c/valid_0 Q $cpu/link_c/skid
    }
    events_valid_one_side {
        # Only a link without any valid register was folded.
        remove_cell $cpu/link_events/gen_stage\[1\].valid_q_reg\[1\]
        foreach bit {0 1} {
            connect $cpu/hart_group/link_events_data_i_$bit I1 $cpu/link_events/valid_0
        }
    }
    moved_register - moved_logic - receive_lut_split {}
    default {error "unknown case $case"}
}

source $checks
# The model's event link carries two of the RTL's payload bits, so the checks
# take that width beside the RTL's. The last two cases keep the RTL's alone.
if {$case ni {events_full_width events_narrower_than_the_rtl}} {
    proc cluster_split_event_widths {} {return {45 2}}
}
foreach step {opt place} {
    source $constraints
    if {$case eq "swapped_event_sides"} {
        # Constraints that put each event payload stage on the other side.
        foreach name [array names reference $cpu/link_events/*payload_q_reg*] {
            set region($name) [string map {
                pblock_cluster_slr1 pblock_links_slr2
                pblock_links_slr2 pblock_cluster_slr1
            } $region($name)]
        }
    }
    # Constraints that miss one cell of the cluster memory or of the fabric.
    if {$case eq "cluster_cell_outside"} {set region($home/state_q_reg) pblock_slr2}
    if {$case eq "fabric_cell_outside"} {set region($fabric/state_q_reg) pblock_cluster_slr1}
    check_cluster_floorplan
}
if {$region_soft(pblock_cluster_slr1) || $region_soft(pblock_links_slr2)} {error "soft cluster region"}

# Put each primitive in its region's SLR. A cell without a region follows the
# first placed driver of its inputs, the worst place for logic on a crossing.
set free {}
foreach name [array names reference] {
    if {$reference($name) eq ""} {continue}
    set block [region_of $name]
    if {$block eq ""} {lappend free $name} else {set placed($name) $region_slr($block)}
}
while {[llength $free]} {
    set waiting {}
    foreach name $free {
        set drivers {}
        foreach pin [lsort [get_pins -of_objects $name -filter {DIRECTION == IN}]] {
            foreach driver [get_pins -leaf -of_objects $net_of($pin) -filter {DIRECTION == OUT}] {
                if {[info exists placed([file dirname $driver])]} {lappend drivers $placed([file dirname $driver])}
            }
        }
        if {[llength $drivers]} {set placed($name) [lindex $drivers 0]} else {lappend waiting $name}
    }
    if {[llength $waiting] == [llength $free]} {error "no placed driver for $waiting"}
    set free $waiting
}
# Physical optimization can move cells after the regions are checked.
switch -- $case {
    moved_register {set placed($cpu/link_wa/gen_stage\[1\].valid_q_reg\[1\]) SLR1}
    moved_logic {set placed($cpu/link_d/gen_stage\[1\].valid_q\[1\]_i_1) SLR2}
    receive_lut_split {set placed($cpu/link_d/gen_stage\[1\].valid_q_reg\[1\]) SLR2}
    payload_gate {
        # Beside the next payload register, on the receiving side.
        set placed($cpu/link_c/gen_stage\[1\].payload_q_reg\[2\]) SLR1
    }
    events_folded_no_hop {
        set placed($cpu/link_events/gen_stage\[1\].payload_q_reg\[2\]) SLR1
        set placed($cpu/link_events/gen_stage\[1\].payload_q_reg\[3\]) SLR1
    }
    reverse_valid {set placed($cpu/link_c/gen_stage\[2\].valid_q_reg\[2\]) SLR2}
    valid_without_first_stage {set placed($cpu/link_c/gen_stage\[1\].valid_q_reg\[1\]) SLR2}
    reversed_events {
        # The event payload crosses from the hart's side to the home's.
        foreach index {0 1} {set placed($cpu/link_events/payload_q_reg\[$index\]) SLR2}
        foreach index {2 3} {set placed($cpu/link_events/gen_stage\[1\].payload_q_reg\[$index\]) SLR1}
    }
    same_stage_event_after_floorplan {
        same_stage_event
        set placed($cpu/link_events/gen_stage\[1\].payload_q_reg\[2\]) SLR1
    }
    event_bit45_gen_stage0_after_floorplan {rename_event_bit45 {gen_stage[0].}}
    event_bit45_gen_stage_neg1_after_floorplan {rename_event_bit45 {gen_stage[-1].}}
    event_bit45_always_stage_neg1_after_floorplan {rename_event_bit45 {gen_always.gen_stage[-1].}}
    event_bit45_stage0_genblk1_after_floorplan {rename_event_bit45 {gen_stage[0].genblk1.}}
    event_bit45_stage1_stage3_after_floorplan {rename_event_bit45 {gen_stage[1].gen_stage[3].}}
    event_bit45_gen_wires_after_floorplan {rename_event_bit45 {gen_wires.}}
    event_bit45_gen_invalid_after_floorplan {rename_event_bit45 {gen_invalid.}}
    skipped_event_stage_after_floorplan {
        skipped_event_stage
        foreach index {2 3} {set placed($cpu/link_events/gen_stage\[1\].payload_q_reg\[$index\]) SLR1}
    }
}
check_cluster_crossings
