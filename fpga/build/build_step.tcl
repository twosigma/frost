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

# Run one Vivado stage in the current directory. build.py launches place and
# route candidates in separate processes, bounded by --jobs.

# Utilities
source [file join [file dirname [info script]] timing_checks.tcl]

proc frost_open_checkpoint {path} {
    global fpga_part_number top_level_module_name
    open_checkpoint $path
    set part [get_property PART [current_design]]
    if {[catch {set top [get_property TOP [current_fileset]]}] || $top eq ""} {
        # A non-project checkpoint need not have an active source fileset.
        if {![regexp -line {^\| Design +: (\S+)} [report_utilization -return_string] -> top]} {
            error "Cannot determine the top of $path"
        }
    }
    if {![string equal -nocase $part $fpga_part_number] || $top ne $top_level_module_name} {
        error "Checkpoint $path has $part/$top, expected $fpga_part_number/$top_level_module_name"
    }
}

proc check_vector_floorplan {} {
    set units [get_cells -quiet -hierarchical -filter {NAME =~ "u_frost_subsystem/*gen_vector_unit.u_vec_unit" && !IS_PRIMITIVE}]
    if {[vcu118_vector_enabled]} {
        if {![llength $units]} {error "Missing vector hierarchy"}
        foreach unit $units {
            set blocks [get_property NAME [get_pblocks -quiet -of_objects $unit]]
            if {"pblock_vec_slr1" ni $blocks || "pblock_slr2" in $blocks} {
                error "Incorrect vector floorplan for $unit: $blocks"
            }
        }
    } elseif {[llength $units]} {
        error "Scalar configuration has a vector hierarchy"
    }
    if {[rvy_vector_enabled]} {
        set soc [get_cells -quiet -hierarchical -filter {NAME =~ "u_frost_subsystem/*/cpu_and_memory_subsystem/soc" && !IS_PRIMITIVE}]
        if {[llength $soc] != 1} {error "Expected one SoC hierarchy, found: $soc"}
        set mac [get_cells -quiet -hierarchical -filter {NAME =~ "u_frost_subsystem/*/cpu_and_memory_subsystem/soc/*gen_nic_mac_10g.nic_mac" && !IS_PRIMITIVE}]
        if {[llength $mac] != 1} {error "Expected one 10G MAC hierarchy, found: $mac"}
        set blocks [get_property NAME [get_pblocks -quiet -of_objects $mac]]
        if {"pblock_nic_mac" ni $blocks || "pblock_soc_any" in $blocks} {
            error "Incorrect 10G MAC floorplan for $mac: $blocks"
        }
        # With the MAC in its own region, Vivado holds the rest of the SoC cell by
        # cell and reports no region for the SoC itself.
        set held [dict create]
        foreach name [get_property NAME [get_cells -quiet -of_objects [get_pblocks pblock_soc_any]]] {
            dict set held $name 1
        }
        if {![dict exists $held $soc]} {
            foreach name [get_property NAME [get_cells $soc/*]] {
                if {$name ne $mac && ![dict exists $held $name]} {
                    error "Incorrect SoC floorplan: $name is not in pblock_soc_any"
                }
            }
        }
    }
}

# build.py --split-cluster-slr1: vcu118_cluster_slr1.xdc places the cluster
# memory in SLR1 and holds the two ends of each coherence_link in different SLRs.

# The links that a split build must contain. Only the misaligned-access engine
# and the vector unit use the line client, so synthesis can remove its links
# without them. link_events carries the L2 fill and prefetch-fill events, which
# the core counts even without the profiling counters.
proc cluster_split_links {} {
    set links {
        link_d link_c link_r link_w link_fatal_in link_dma_req
        link_p link_g link_u link_wa link_fatal_out link_dma_resp link_events
        link_down_req link_down_resp
    }
    if {[getenv_default FROST_MISALIGNED_HW 1] ne "0" || [vcu118_vector_enabled]} {
        lappend links link_line_d link_line_c link_line_g link_line_u
    }
    return $links
}

# The path of cpu_top, which holds the hart, the links and the cluster memory.
proc cluster_split_cpu {} {
    set cluster [get_cells -quiet -hierarchical -filter {NAME =~ "u_frost_subsystem/*/cluster_memory" && !IS_PRIMITIVE}]
    if {[llength $cluster] != 1} {
        error "Expected one cluster memory, found [llength $cluster]"
    }
    return [file dirname [get_property NAME $cluster]]
}

# The link that holds a cell, "cluster" for the other SLR1 logic, or an empty string.
proc cluster_split_owner {cpu cell} {
    if {[string first $cpu/ $cell] != 0} {return ""}
    set path [string range $cell [string length $cpu/] end]
    if {[regexp {^(?:cluster_memory/)?(link_[a-z_]+)/} $path -> link]} {return $link}
    if {[string match cluster_memory/* $path] && ![string match cluster_memory/memory_fabric/* $path]} {
        return cluster
    }
    return ""
}

# The SLR a link's packets leave and the SLR they arrive in, as
# vcu118_cluster_slr1.xdc places the two ends.
proc cluster_split_direction {link} {
    if {$link in {link_d link_c link_r link_w link_line_d link_line_c
        link_fatal_in link_dma_req link_down_resp}} {
        return {SLR2 SLR1}
    }
    return {SLR1 SLR2}
}

# The bits of link_events' payload: the 18 of cache_instance_perf_events_t and
# the 27 of cache_write_perf_events_t in cache_perf_pkg.sv, as cpu_top.sv
# connects them.
proc cluster_split_event_widths {} {
    return 45
}

# The coherence_link generate variant of each link, matching cpu_top.sv and
# frost_cluster_memory.sv.
proc cluster_split_link_kind {link} {
    if {$link eq "link_p"} {return credit_one}
    if {$link eq "link_w"} {return mirror}
    if {$link in {link_d link_c link_line_d link_line_c link_dma_req link_down_req}} {
        return credit
    }
    if {$link in {link_r link_g link_u link_line_g link_line_u link_wa
        link_fatal_in link_fatal_out link_events link_dma_resp link_down_resp}} {
        return always
    }
    return ""
}

# Whether an explicit generate path (named scopes with anonymous genblk entries
# removed, plus an optional loop block and its index) can hold bit index of
# signal in a link of the given kind at FROST_MEMORY_LINK_STAGES. Flattened
# names omit scopes. A payload index counts bits, so its stage depends on the
# link's width.
proc cluster_split_scope_holds {kind scopes loop loop_index signal index} {
    set stages [getenv_default FROST_MEMORY_LINK_STAGES 0]
    if {$stages <= 0} {return 0}
    if {$kind eq "always" && $signal eq "return"} {return 0}
    if {$signal ne "payload" && $index >= $stages} {return 0}
    if {$kind eq "credit_one"} {
        if {$loop eq "gen_return"} {
            return [expr {$scopes in {{} gen_credit_one} && $signal eq "return" &&
                $loop_index >= 1 && $loop_index < $stages && $index == $loop_index}]
        }
        if {$loop eq "gen_middle"} {
            return [expr {$scopes in {{} gen_credit_one gen_stages {gen_credit_one gen_stages}} &&
                $signal in {valid payload} && $loop_index >= 1 && $loop_index + 1 < $stages &&
                ($signal eq "payload" || $index == $loop_index)}]
        }
        if {$loop ne ""} {return 0}
        if {"gen_one_stage" in $scopes} {
            return [expr {$scopes in {gen_one_stage {gen_credit_one gen_one_stage}} &&
                $stages == 1 && $signal in {valid payload} &&
                ($signal eq "payload" || $index == 0)}]
        }
        if {"gen_stages" in $scopes} {
            return [expr {$scopes in {gen_stages {gen_credit_one gen_stages}} &&
                $stages >= 2 && $signal in {valid payload}}]
        }
        return [expr {$scopes in {{} gen_credit_one}}]
    }
    set top [dict get {always gen_always credit gen_credit mirror gen_mirror} $kind]
    if {$scopes ni [list {} $top]} {return 0}
    if {$loop eq "gen_stage"} {
        if {$loop_index < 1 || $loop_index >= $stages} {return 0}
        return [expr {$signal eq "payload" || $index == $loop_index}]
    }
    return [expr {$loop eq ""}]
}

# Whether the suffix after a stage register's closing bracket is empty or
# composed solely of replica suffixes (_rep or _replica variants).
proc cluster_split_replica_suffix {suffix} {
    return [regexp {^(?:_rep(?:lica)?[_0-9]*)*$} $suffix]
}

# Parse a cell as a link stage register: {link signal index base suffix}, or an
# empty list for any other cell. base ends at the closing bracket of the stage
# register itself and suffix is everything after it, so grouping, duplicate
# detection and replica checks share one boundary. A cell in another block or in
# a generate scope or loop that cannot hold it for its link kind and stage count
# is rejected; flattened names remain accepted. A name that adds a suffix to a
# stage register's name stays in that stage's group so copies are checked.
proc cluster_split_parse_stage {cpu cell} {
    set link [cluster_split_owner $cpu $cell]
    set kind [cluster_split_link_kind $link]
    set parent [expr {[string match link_down_* $link] ? "$cpu/cluster_memory" : $cpu}]
    set scopes_pat {((?:(?:gen_always|gen_credit_one|gen_credit|gen_mirror|gen_one_stage|gen_stages|genblk[0-9]+)\.)*)}
    set loops_pat {(?:(gen_stage|gen_middle|gen_return)\[([0-9]+)\]\.)?}
    set reg_pat {(valid|return|payload)_q_reg\[([0-9]+)\]}
    set tail [file tail $cell]
    if {$kind eq "" || [file dirname $cell] ne "$parent/$link" ||
        ![regexp "^($scopes_pat$loops_pat$reg_pat)(.*)\$" $tail -> base_tail scope_prefix loop loop_index signal index suffix] ||
        ![regexp {^(?:0|[1-9][0-9]*)$} $index] ||
        ($loop ne "" && ![regexp {^(?:0|[1-9][0-9]*)$} $loop_index])} {
        return {}
    }
    set scopes [lsearch -all -inline -not -glob [split [string trimright $scope_prefix .] .] genblk*]
    if {![cluster_split_scope_holds $kind $scopes $loop $loop_index $signal $index] ||
        ![string match FD* [get_property REF_NAME [get_cells $cell]]]} {
        return {}
    }
    return [list $link $signal $index "[file dirname $cell]/$base_tail" $suffix]
}

# The stage register a cell is, as {link signal index}, or an empty list for any
# other cell. A payload index counts bits, not stages.
proc link_stage_register {cpu cell} {
    return [lrange [cluster_split_parse_stage $cpu $cell] 0 2]
}

# Whether a stage register's name is its own or that of a replica, to which
# synthesis adds _rep and physical optimization _replica. Anchors at the first
# stage register token so a trailing _q_reg[n] inside a suffix cannot pass.
proc cluster_split_replica_name {cell} {
    if {![regexp {(?:^|\.)(?:valid|return|payload)_q_reg\[[0-9]+\](.*)$} [file tail $cell] -> suffix]} {
        return 0
    }
    return [cluster_split_replica_suffix $suffix]
}

# Every link's stage registers: {link signal index} to the cells, copies
# included. Copies of a register keep its name, so two names for one stage mean
# that the netlist does not read as the checks expect, and they stop.
proc cluster_split_stage_registers {cpu} {
    set registers [dict create]
    set names [dict create]
    foreach cell [get_cells -quiet -hierarchical -filter "REF_NAME =~ FD* && (NAME =~ $cpu/link_* || NAME =~ $cpu/cluster_memory/link_*)"] {
        set name [get_property NAME $cell]
        set parsed [cluster_split_parse_stage $cpu $name]
        if {![llength $parsed]} {continue}
        lassign $parsed link signal index copied
        set stage [list $link $signal $index]
        if {[dict exists $names $stage] && [dict get $names $stage] ne $copied} {
            error "$link has two registers for one stage in the cluster floorplan:\
                [dict get $names $stage] and $copied"
        }
        dict set names $stage $copied
        dict lappend registers $stage $name
    }
    return $registers
}

# link_events packs bit b of stage s at payload index s * width + b. Its top bit
# is the L2 fill event, which the core always counts, so the highest index
# belongs to the last stage and gives the width. Zero unless that is a width of
# the event vector, since the indexes that synthesis leaves do not show it, and
# unless every register in a loop block is at the stage that the block names.
proc cluster_split_event_width {registers} {
    set top -1
    set named {}
    dict for {stage cells} $registers {
        lassign $stage link signal index
        if {$link ne "link_events" || $signal ne "payload"} {continue}
        set top [expr {max($top, $index)}]
        foreach cell $cells {
            if {[regexp {(gen_(?:stage|middle))\[([0-9]+)\]\.} [file tail $cell] -> loop_name loop]} {
                lappend named $index $loop_name $loop
            }
        }
    }
    if {$top < 0} {return 0}
    set has_trusted_top 0
    foreach cell [dict get $registers [list link_events payload $top]] {
        if {[cluster_split_replica_name $cell]} {set has_trusted_top 1; break}
    }
    if {!$has_trusted_top} {return 0}
    set stages [getenv_default FROST_MEMORY_LINK_STAGES 0]
    if {$stages <= 0 || ($top + 1) % $stages} {return 0}
    set width [expr {($top + 1) / $stages}]
    if {$width ni [cluster_split_event_widths]} {return 0}
    foreach {index loop_name loop} $named {
        scan $index %d idx_num
        scan $loop %d loop_num
        if {$loop_name ne "gen_stage" || $loop_num < 1 || $loop_num >= $stages ||
            $idx_num / $width != $loop_num} {return 0}
    }
    return $width
}

# True if link_events contains a payload flip-flop directly in link_events
# whose name carries an explicit coherence_link generate token (or is unlooped)
# and fails strict cluster_split_parse_stage validation, so impossible branches,
# signed indices and repeated or misplaced loops cannot be dropped before
# cluster_split_event_width runs. Unlooped, flattened and unrelated sub-block
# names remain legal.
proc cluster_split_bad_event_payload {cpu} {
    set link_gen {^(?:gen_(?:always|credit_one|credit|mirror|one_stage|stages|stage|middle|return|wires|invalid)(?:\[.*)?|genblk[0-9]*(?:\[.*)?)$}
    foreach cell [get_cells -quiet -hierarchical -filter "REF_NAME =~ FD* && NAME =~ $cpu/link_events/*payload_q_reg*"] {
        set name [get_property NAME $cell]
        if {[file dirname $name] ne "$cpu/link_events"} {continue}
        set tail [file tail $name]
        set pos [string first {payload_q_reg[} $tail]
        if {$pos < 0} {continue}
        if {$pos == 0} {
            set candidate 1
        } else {
            set prefix [string range $tail 0 [expr {$pos - 1}]]
            if {[string index $prefix end] ne "."} {continue}
            set first [lindex [split $prefix .] 0]
            set candidate [regexp $link_gen $first]
        }
        if {$candidate && ![llength [cluster_split_parse_stage $cpu $name]]} {
            return 1
        }
    }
    return 0
}

# Synthesis can fold away the event link's valid registers, whose input is tied
# high. Only a base or recognized replica valid stage register shows that it
# did not.
proc cluster_split_events_folded {registers} {
    dict for {stage cells} $registers {
        if {[lrange $stage 0 1] ne {link_events valid}} {continue}
        foreach cell $cells {
            if {[cluster_split_replica_name $cell]} {return 0}
        }
    }
    return 1
}

# Whether stage register `to` is in the second stage of the lane whose first
# stage is `from`: the step that crosses the boundary. A valid bit's stages are
# one index apart, and a payload bit's the payload's width, so the first stage
# holds the indexes below that.
proc cluster_split_first_step {from to width} {
    if {![llength $from]} {return 0}
    lassign $from link signal index
    return [expr {$index < $width && $to eq [list $link $signal [expr {$index + $width}]]}]
}

# The pin that drives a register's data input.
proc cluster_split_data_driver {cell} {
    set data [get_pins -quiet -of_objects [get_cells $cell] -filter {REF_PIN_NAME == D}]
    return [get_pins -quiet -leaf -of_objects [get_nets -quiet -of_objects $data] -filter {DIRECTION == OUT}]
}

# The net on a register's data input, by the one name that it has across the
# hierarchy. It tells apart registers that no cell drives.
proc cluster_split_data_net {cell} {
    set data [get_pins -quiet -of_objects [get_cells $cell] -filter {REF_PIN_NAME == D}]
    set net [get_nets -quiet -of_objects $data]
    return [expr {[llength $net] ? [get_property PARENT $net] : "no net on $cell"}]
}

# Whether an event payload register on the sending side of the floorplan feeds
# the next stage of its lane on the receiving side.
proc cluster_split_event_payload_crosses {cpu} {
    if {[cluster_split_bad_event_payload $cpu]} {return 0}
    set registers [cluster_split_stage_registers $cpu]
    set width [cluster_split_event_width $registers]
    set sides [string map {SLR1 pblock_cluster_slr1 SLR2 pblock_links_slr2} \
        [cluster_split_direction link_events]]
    dict for {stage cells} $registers {
        if {[lrange $stage 0 1] ne {link_events payload}} {continue}
        foreach cell $cells {
            set driver [cluster_split_data_driver $cell]
            if {[llength $driver] != 1} {continue}
            set source [get_property PARENT_CELL $driver]
            if {[cluster_split_first_step [link_stage_register $cpu $source] $stage $width] &&
                [cluster_split_replica_name $source] && [cluster_split_replica_name $cell] &&
                $sides eq [list [get_pblocks -quiet -of_objects [get_cells $source]] \
                    [get_pblocks -quiet -of_objects [get_cells $cell]]]} {
                return 1
            }
        }
    }
    return 0
}

# Primitives that match the filter and are in none of the named regions. Moving a cell
# out of a region its parent is in makes Vivado assign the parent's other
# contents one by one, so the parent itself then has no region to look at.
proc cells_outside_pblocks {filter pblocks} {
    foreach pblock $pblocks {append filter " && PBLOCK != $pblock"}
    return [get_cells -quiet -hierarchical -filter "IS_PRIMITIVE && REF_NAME != GND && REF_NAME != VCC && $filter"]
}

# Before placement starts, reject registers that vcu118_cluster_slr1.xdc missed
# and stages that synthesis merged into shift registers.
proc check_cluster_floorplan {} {
    set cpu [cluster_split_cpu]
    set cluster $cpu/cluster_memory
    # The fabric and its reset leaf stay in SLR2; the links are checked below.
    set loose [cells_outside_pblocks "NAME =~ $cluster/* && NAME !~ $cluster/memory_fabric/* && NAME !~ $cluster/link_* && NAME !~ $cluster/*rst_leaf_q_reg*" pblock_cluster_slr1]
    if {[llength $loose]} {
        error "Incorrect cluster memory floorplan: [llength $loose] cells outside pblock_cluster_slr1, first [lindex $loose 0]"
    }
    # A fabric LUT that drives a link register is in the links' SLR2 region.
    set loose [cells_outside_pblocks "NAME =~ $cluster/memory_fabric/*" {pblock_slr2 pblock_links_slr2}]
    if {[llength $loose]} {
        error "Incorrect memory fabric floorplan: [llength $loose] cells outside SLR2, first [lindex $loose 0]"
    }
    set regions [dict create]
    foreach register [get_cells -quiet -hierarchical -filter "(REF_NAME =~ FD* || REF_NAME =~ SRL*) && (NAME =~ $cpu/link_* || NAME =~ $cpu/cluster_memory/link_*)"] {
        set name [get_property NAME $register]
        if {[string match SRL* [get_property REF_NAME $register]]} {
            error "Link stages were merged into the shift register $name"
        }
        set block [get_pblocks -quiet -of_objects $register]
        if {$block ni {pblock_cluster_slr1 pblock_links_slr2}} {
            error "Link register $name has no side in the cluster floorplan: '$block'"
        }
        set kind [expr {[string match *payload_q_reg* $name] ? "payload" : "control"}]
        dict set regions [cluster_split_owner $cpu $name] $kind $block 1
    }
    # link_fatal_in has no payload, and synthesis can merge the payloads of two
    # links that send the same data. Every link has control registers, except
    # that synthesis can fold away the tied-high valid bits of link_events. Its
    # payload must then span the two SLRs and cross from its first stage into the
    # second.
    set stage_registers [cluster_split_stage_registers $cpu]
    foreach link [cluster_split_links] {
        foreach kind {control payload} {
            set sides($kind) 0
            if {[dict exists $regions $link $kind]} {
                set sides($kind) [dict size [dict get $regions $link $kind]]
            }
        }
        set folded [expr {$link eq "link_events" && [cluster_split_events_folded $stage_registers]}]
        if {!$folded && $sides(control) != 2} {
            error "$link needs control registers in both SLRs of the cluster floorplan"
        }
        if {$sides(payload) != 2 && ($folded || $sides(payload) != 0)} {
            error "$link needs payload registers in both SLRs of the cluster floorplan"
        }
        if {$folded && ![cluster_split_event_payload_crosses $cpu]} {
            error "$link needs a registered payload crossing into its next stage in the cluster floorplan"
        }
    }
}

# Names of the nets with cells in more than one SLR. A net that crosses
# hierarchy has one segment per level; PARENT names the driver's segment.
proc slr_crossing_nets {} {
    set regions [dict create]
    foreach slr [get_slrs] {
        set cells [get_cells -quiet -of_objects [get_clock_regions -of_objects $slr]]
        if {![llength $cells]} {continue}
        set nets [get_nets -quiet -of_objects $cells -filter {TYPE != POWER && TYPE != GROUND && TYPE != GLOBAL_CLOCK}]
        if {![llength $nets]} {continue}
        foreach name [lsort -unique [get_property PARENT $nets]] {dict incr regions $name}
    }
    set crossing {}
    dict for {name count} $regions {
        if {$count > 1} {lappend crossing $name}
    }
    return $crossing
}

# The SLR of a pin's cell. The pin itself has none when its net stays inside one
# logic block, as from a LUT to the register beside it.
proc pin_slr {pin} {
    return [get_slrs -quiet -of_objects [get_cells [get_property PARENT_CELL $pin]]]
}

# The next valid or credit-return register of a link can take its data from one
# LUT, which adds the reset or the probe link's hold. Both the source and every
# load must be a base stage register or a recognized replica, the source must be
# the stage before the loads, and the LUT may drive nothing but their data
# inputs in its own SLR. Returns those registers, or an empty list otherwise.
proc link_receive_lut {cpu link source cell slr} {
    if {![string match LUT* [get_property REF_NAME [get_cells $cell]]]} {return {}}
    set src_parsed [cluster_split_parse_stage $cpu $source]
    if {![llength $src_parsed]} {return {}}
    lassign $src_parsed owner signal index _ src_suffix
    if {$owner ne $link || $signal ni {valid return} ||
        ![cluster_split_replica_suffix $src_suffix]} {return {}}
    set next [list $link $signal [expr {$index + 1}]]
    set output [get_nets -of_objects [get_pins -of_objects [get_cells $cell] -filter {DIRECTION == OUT}]]
    set registers {}
    foreach load [get_pins -quiet -leaf -of_objects $output -filter {DIRECTION == IN}] {
        set sink [get_property PARENT_CELL $load]
        set parsed [cluster_split_parse_stage $cpu $sink]
        if {[get_property REF_PIN_NAME $load] ne "D" || ![llength $parsed] ||
            [lrange $parsed 0 2] ne $next ||
            ![cluster_split_replica_suffix [lindex $parsed 4]] ||
            [pin_slr $load] ne $slr} {return {}}
        lappend registers $sink
    }
    return $registers
}

# Vivado names a reset leaf register rst_leaf_q_reg[n] inside g_rst_leaves, and
# a replica of it adds _rep or _replica. A LUT or any other cell with a similar
# name is not a leaf.
proc reset_leaf_register {cell} {
    return [expr {[string match FD* [get_property REF_NAME [get_cells $cell]]] &&
        [regexp {(?:^|[./])g_rst_leaves\.(?:g_load\.|g_set\.)?rst_leaf_q_reg\[[0-9]+\](?:_rep(?:lica)?(?:__?[0-9]+)?)*$} $cell]}]
}

# Whether every pin takes the look-ahead reset into a reset leaf register.
proc reset_leaf_inputs {pins} {
    foreach pin $pins {
        if {[get_property REF_PIN_NAME $pin] ni {D S R PRE CLR} ||
            ![reset_leaf_register [get_property PARENT_CELL $pin]]} {return 0}
    }
    return [llength $pins]
}

# After placement, read every net that crosses an SLR boundary. A net of the
# cluster memory or its links must leave a register and enter registers, so no
# logic shares the crossing's clock period, and a link's net must enter their
# data inputs. Every link must also carry its valid bit across, in the link's
# direction, from the first stage into every register of the next, or its
# payload where synthesis folded the tied-high valid bits of link_events away.
# Replicas of the sending register must take the same data as it. This finds
# stages that synthesis merged into shift registers and logic that moved across
# a stage. Resets, global buffers, the vector unit's split and other nets are
# counted but do not fail.
proc check_cluster_crossings {} {
    set cpu [cluster_split_cpu]
    set registers [cluster_split_stage_registers $cpu]
    set event_width [expr {[cluster_split_bad_event_payload $cpu] ? 0 : [cluster_split_event_width $registers]}]
    set events_folded [cluster_split_events_folded $registers]
    array set count {registered 0 receive_lut 0 transmit_site 0 receive_site 0 reset 0 global 0 vector 0 other 0}
    # The stage registers that take their data across their link's boundary.
    array set crossed {}
    array set lut_return_sources {}
    set failures {}
    foreach name [slr_crossing_nets] {
        set net [get_nets $name]
        set driver [get_pins -quiet -leaf -of_objects $net -filter {DIRECTION == OUT}]
        if {[llength $driver] != 1} {
            # A device port drives the net, or the crossing has no single source.
            set source ""
            set source_slr ""
            set source_reference ""
        } else {
            set source [get_property PARENT_CELL $driver]
            set source_slr [pin_slr $driver]
            set source_reference [get_property REF_NAME [get_cells $source]]
        }
        # Global routing carries a clock or a high-fanout reset to every SLR.
        if {[string match BUFG* $source_reference]} {
            incr count(global)
            continue
        }
        # The loads on the other side of the boundary, and their cells.
        set loads {}
        set sinks {}
        foreach load [get_pins -quiet -leaf -of_objects $net -filter {DIRECTION == IN}] {
            set slr [pin_slr $load]
            if {$slr ne $source_slr} {
                lappend loads $load
                dict set sinks [get_property PARENT_CELL $load] $slr
            }
        }
        set cells [list $source {*}[dict keys $sinks]]
        set owners [lmap cell $cells {cluster_split_owner $cpu $cell}]
        if {![llength [lsearch -all -inline -not -exact $owners ""]]} {
            if {[lsearch -glob $cells *gen_vector_unit.u_vec_unit/*] >= 0} {
                incr count(vector)
            } else {
                incr count(other)
            }
            continue
        }
        # Reset leaves drive both ends of a link, and the leaves load a
        # look-ahead reset that comes from logic.
        if {($source ne "" && [reset_leaf_register $source]) || [reset_leaf_inputs $loads]} {
            incr count(reset)
            continue
        }
        if {$source eq "" || ![dict size $sinks]} {
            lappend failures "$name has no single driver"
            continue
        }
        if {![string match FD* $source_reference]} {
            lappend failures "$name leaves $source_reference $source"
            continue
        }
        set link [lindex $owners 0]
        set from [link_stage_register $cpu $source]
        set failure ""
        set luts 0
        set sites 0
        # The registers this net brings data into, each with its SLR.
        set arrivals {}
        foreach load $loads {
            set sink [get_property PARENT_CELL $load]
            set reference [get_property REF_NAME [get_cells $sink]]
            set slr [dict get $sinks $sink]
            if {[string match FD* $reference]} {
                # A link's crossing is data, not an enable or a reset.
                if {[get_property REF_PIN_NAME $load] ne "D" &&
                    ([string match link_* $link] || [string match link_* [cluster_split_owner $cpu $sink]])} {
                    set failure "$name enters $reference $load"
                    break
                }
                incr sites [string match LAGUNA_* [get_property LOC [get_cells $sink]]]
                lappend arrivals $sink $slr
            } elseif {[string match link_* $link] &&
                [llength [set fed [link_receive_lut $cpu $link $source $sink $slr]]]} {
                # The LUT feeds only the next stage's data inputs.
                incr luts
                foreach register $fed {lappend arrivals $register $slr}
            } else {
                set failure "$name enters $reference $sink"
                break
            }
        }
        if {$failure ne ""} {
            lappend failures $failure
            continue
        }
        incr count([expr {$luts ? "receive_lut" : "registered"}])
        if {$luts && [lindex $from 1] eq "return"} {
            set lut_return_sources($from) 1
        }
        incr count(transmit_site) [string match LAGUNA_* [get_property LOC [get_cells $source]]]
        incr count(receive_site) [expr {$sites == [llength $loads]}]
        set width [expr {[lindex $from 1] eq "payload" ? $event_width : 1}]
        foreach {register slr} $arrivals {
            if {[list $source_slr $slr] eq [cluster_split_direction $link] &&
                [cluster_split_first_step $from [link_stage_register $cpu $register] $width]} {
                set crossed($register) 1
            }
        }
    }
    foreach link [cluster_split_links] {
        set signal [expr {$link eq "link_events" && $events_folded ? "payload" : "valid"}]
        set width [expr {$signal eq "payload" ? $event_width : 1}]
        # A stage that data crosses into takes it in every one of its registers,
        # and the copies of the sending register all hold the same data.
        set stages 0
        dict for {stage cells} $registers {
            if {[lrange $stage 0 1] ne [list $link $signal]} {continue}
            set missed [lmap cell $cells {if {[info exists crossed($cell)]} continue; set cell}]
            if {[llength $missed] == [llength $cells]} {continue}
            foreach cell $missed {
                lappend failures "$link has no registered $signal crossing into $cell"
            }
            set sending [dict get $registers [list $link $signal [expr {[lindex $stage 2] - $width}]]]
            if {[llength [lsort -unique [lmap cell $sending {cluster_split_data_net $cell}]]] > 1} {
                lappend failures "$link sends $signal from copies with different data: [join $sending {, }]"
            }
            # Require a base name or recognized replica on both sides before
            # counting this stage as positive crossing evidence.
            set trusted_rx [lmap cell $cells {
                if {[info exists crossed($cell)] && [cluster_split_replica_name $cell]} {set cell} else continue
            }]
            set trusted_tx [lmap cell $sending {
                if {[cluster_split_replica_name $cell]} {set cell} else continue
            }]
            if {[llength $trusted_rx] && [llength $trusted_tx]} {incr stages}
        }
        if {!$stages} {lappend failures "$link has no registered $signal crossing"}
    }
    foreach from [lsort [array names lut_return_sources]] {
        set sending [dict get $registers $from]
        if {[llength [lsort -unique [lmap cell $sending {cluster_split_data_net $cell}]]] > 1} {
            lappend failures "[lindex $from 0] sends return from copies with different data: [join $sending {, }]"
        }
    }
    puts "FROST_SLR_CROSSING cluster registered=$count(registered) receive_lut=$count(receive_lut)\
        transmit_registers=$count(transmit_site) receive_registers=$count(receive_site)\
        reset=$count(reset) failures=[llength $failures]"
    puts "FROST_SLR_CROSSING report_only global=$count(global) vector=$count(vector) other=$count(other)"
    foreach failure [lrange $failures 0 19] {puts "FROST_SLR_CROSSING failure: $failure"}
    if {[llength $failures]} {
        error "[llength $failures] cluster SLR crossing failure(s), first: [lindex $failures 0]"
    }
}

# Incremental placement carries its reference's negative WNS target into saved
# checkpoints. Remove that history before later optimization, without changing
# the placed/routed design or the original checkpoint bound to the timing gate.
proc primitive_placement_snapshot {} {
    set cells [get_cells -hier -filter {IS_PRIMITIVE}]
    set rows {}
    foreach name [get_property NAME $cells] loc [get_property LOC $cells] bel [get_property BEL $cells] ref [get_property REF_NAME $cells] level [get_property PRIMITIVE_LEVEL $cells] {
        # A macro's BEL can be a constraint alias: unlocking DDR OBUFDS changes
        # OUTINV to OUTBUF without moving a leaf. Unplaced aliases can also have
        # BEL constraints. Compare actual BELs for both and LOC/BEL for placed leaves.
        if {$level eq "MACRO" || $loc eq ""} {
            set bel [lsort [get_bels -quiet -of_objects [get_cells -quiet $name]]]
        }
        lappend rows [list $name $loc $bel $ref]
    }
    return [lsort -index 0 $rows]
}

proc current_setup_hold_slacks {} {
    set result {}
    foreach delay_type {max min} {
        lappend result [get_property SLACK [get_timing_paths -delay_type $delay_type -max_paths 1]]
    }
    return $result
}

proc open_timing_checkpoint {checkpoint_path work_directory} {
    global script_directory
    frost_open_checkpoint $checkpoint_path
    source [file join $script_directory x3_local_placement.tcl]
    frost_x3_local_placement::recover_unfixed_ports $checkpoint_path
    if {[frost_x3_local_placement::saved_constraints] ne ""} {
        set placement [primitive_placement_snapshot]
        set slacks [current_setup_hold_slacks]
        frost_x3_local_placement::release
        if {$placement ne [primitive_placement_snapshot] || $slacks ne [current_setup_hold_slacks]} {
            error "Removing temporary placement constraints changed placement or timing"
        }
        puts "FROST_TIMING_FLOW placement_preservation=off setup_hold_slacks=$slacks"
    }
    # The report is empty for a checkpoint without incremental history.
    if {[string trim [report_incremental_reuse -return_string]] eq ""} {return}

    set placement [primitive_placement_snapshot]
    set slacks [current_setup_hold_slacks]
    set clean_checkpoint [file join $work_directory timing_input.dcp]
    set write_incremental [get_param checkpoint.writeIncrFile]
    try {
        set_param checkpoint.writeIncrFile 0
        write_checkpoint -force $clean_checkpoint
    } finally {
        set_param checkpoint.writeIncrFile $write_incremental
    }
    close_design
    frost_open_checkpoint $clean_checkpoint

    if {[string trim [report_incremental_reuse -return_string]] ne ""} {
        error "Incremental timing target survived checkpoint conversion"
    }
    if {$placement ne [primitive_placement_snapshot] || $slacks ne [current_setup_hold_slacks]} {
        error "Removing incremental history changed placement or timing"
    }
    puts "FROST_TIMING_FLOW incremental=off preserved_cells=[llength $placement] setup_hold_slacks=$slacks"
}

# Generate CSV only when the summary and the path query agree.
proc write_failing_paths_csv {output_file timing_report_file} {
    set max_paths [dict get [get_setup_timing_summary $timing_report_file] failing]
    puts "Detected $max_paths failing setup endpoints from timing report"
    set paths {}
    if {$max_paths > 0} {
        set paths [get_timing_paths -max_paths $max_paths -nworst 1 -slack_lesser_than 0 -delay_type max]
    }
    if {[llength $paths] != $max_paths} {
        error "Expected $max_paths failing endpoints, got [llength $paths] paths"
    }

    set fh [open $output_file w]

    puts $fh "slack_ns,requirement_ns,logic_delay_ns,net_delay_ns,logic_levels,routes,high_fanout,startpoint,endpoint,start_clock,end_clock,path_group"

    foreach path $paths {
        set slack [get_property SLACK $path]
        set requirement [get_property REQUIREMENT $path]
        set logic_delay [get_property DATAPATH_LOGIC_DELAY $path]
        set net_delay [get_property DATAPATH_NET_DELAY $path]
        set logic_levels [get_property LOGIC_LEVELS $path]
        set startpoint [get_property STARTPOINT_PIN $path]
        set endpoint [get_property ENDPOINT_PIN $path]
        set start_clk [get_property STARTPOINT_CLOCK $path]
        set end_clk [get_property ENDPOINT_CLOCK $path]
        set path_group [get_property GROUP $path]

        set nets [get_nets -of_objects $path -quiet]
        set routes [llength $nets]
        set high_fanout 0
        foreach net $nets {
            set fanout [get_property FLAT_PIN_COUNT $net]
            if {$fanout > $high_fanout} {
                set high_fanout $fanout
            }
        }

        puts $fh "$slack,$requirement,$logic_delay,$net_delay,$logic_levels,$routes,$high_fanout,\"$startpoint\",\"$endpoint\",$start_clk,$end_clk,$path_group"
    }

    close $fh
    puts "Wrote [llength $paths] failing setup paths to $output_file"
}

# Recursively read file list and expand nested file lists
proc flatten_rtl_file_list {file_list_path project_root} {
    set rtl_files_list {}
    set file_handle [open $file_list_path r]

    while {[gets $file_handle current_line] >= 0} {
        set current_line [string trim $current_line]
        if {$current_line eq "" || [string match "#*" $current_line]} {continue}

        set current_line [string map [list {$(ROOT)} $project_root] $current_line]

        if {[string match {-f *} $current_line]} {
            foreach {flag nested_file_list} $current_line {}
            lappend rtl_files_list {*}[flatten_rtl_file_list $nested_file_list $project_root]
        } elseif {[string match {+incdir+*} $current_line]} {
            lappend rtl_files_list $current_line
        } else {
            lappend rtl_files_list $current_line
        }
    }
    close $file_handle
    return $rtl_files_list
}

proc getenv_default {name default_value} {
    if {[info exists ::env($name)] && $::env($name) ne ""} {
        return $::env($name)
    }
    return $default_value
}

proc vcu118_vector_enabled {} {
    set vector [getenv_default FROST_VECTOR 0]
    if {$vector ni {0 1}} {
        error "FROST_VECTOR must be 0 or 1 (got '$vector')"
    }
    return $vector
}

# build.py --rvy --vector on the VCU118 also takes vcu118_rvy_vector.xdc.
proc rvy_vector_enabled {} {
    return [expr {[vcu118_vector_enabled] eq "1" && [getenv_default FROST_RVY 0] eq "1"}]
}

# build.py --memory-link-stages and --split-cluster-slr1. Every other board
# builds the links as wires, so a stray setting must not reach its netlist.
# Every step refuses a combination its board cannot build.
proc memory_link_stages {board_name} {
    set stages [getenv_default FROST_MEMORY_LINK_STAGES 0]
    if {$stages ni {0 1 2 3}} {
        error "FROST_MEMORY_LINK_STAGES must be 0, 1, 2 or 3 (got '$stages')"
    }
    set split [getenv_default FROST_SPLIT_CLUSTER_SLR1 0]
    if {$split ni {0 1}} {
        error "FROST_SPLIT_CLUSTER_SLR1 must be 0 or 1 (got '$split')"
    }
    if {$board_name ne "vcu118" && ($stages ne "0" || $split ne "0")} {
        error "FROST_MEMORY_LINK_STAGES and FROST_SPLIT_CLUSTER_SLR1 are only supported for vcu118"
    }
    if {$split eq "1" && $stages < 2} {
        error "FROST_SPLIT_CLUSTER_SLR1 needs FROST_MEMORY_LINK_STAGES 2 or 3"
    }
    return $stages
}

proc cluster_split_enabled {board_name} {
    memory_link_stages $board_name
    return [getenv_default FROST_SPLIT_CLUSTER_SLR1 0]
}

# build.py --debug-ila: gather every MARK_DEBUG net (the FROST_DEBUG_FETCH_ILA
# mirrors) into one ILA on the CPU clock, one probe per bus, bit 0 first. Runs
# on the synthesized design before the checkpoint is written; the bitstream
# step then also writes the probes file.
proc frost_insert_fetch_ila {clock_net_name depth} {
    set marked [get_nets -hierarchical -filter {MARK_DEBUG == 1}]
    if {[llength $marked] == 0} {
        error "FROST_DEBUG_ILA: no MARK_DEBUG nets (FROST_DEBUG_FETCH_ILA not defined?)"
    }
    array set groups {}
    foreach net $marked {
        set name [get_property NAME $net]
        if {[regexp {^(.*)\[(\d+)\]$} $name -> base index]} {
            lappend groups($base) [list $index $name]
        } else {
            lappend groups($name) [list 0 $name]
        }
    }
    create_debug_core u_ila_fetch ila
    set core [get_debug_cores u_ila_fetch]
    set_property C_DATA_DEPTH $depth $core
    set_property C_TRIGIN_EN false $core
    set_property C_TRIGOUT_EN false $core
    set_property C_ADV_TRIGGER false $core
    set_property C_INPUT_PIPE_STAGES 2 $core
    set_property C_EN_STRG_QUAL true $core
    set_property ALL_PROBE_SAME_MU true $core
    set_property ALL_PROBE_SAME_MU_CNT 2 $core
    set_property port_width 1 [get_debug_ports u_ila_fetch/clk]
    connect_debug_port u_ila_fetch/clk [get_nets $clock_net_name]
    set probe_index 0
    foreach base [lsort -dictionary [array names groups]] {
        set nets [list]
        foreach bit [lsort -integer -index 0 $groups($base)] {
            lappend nets [lindex $bit 1]
        }
        if {$probe_index > 0} {
            create_debug_port u_ila_fetch probe
        }
        set port [get_debug_ports u_ila_fetch/probe$probe_index]
        set_property port_width [llength $nets] $port
        set_property PROBE_TYPE DATA_AND_TRIGGER $port
        connect_debug_port $port [get_nets $nets]
        puts "ILA probe$probe_index <= $base ([llength $nets] bits)"
        incr probe_index
    }
    # The core is implemented when the opt step reopens the checkpoint in
    # non-project mode; here (project mode) implement_debug_core insists on
    # a saved design. The definitions travel in the checkpoint's constraints.
    puts "Fetch ILA: $probe_index probes, depth $depth, clock $clock_net_name"
}

proc split_env_list {value} {
    set normalized [string map [list "," " " ":" " "] $value]
    set result [list]
    foreach item [split $normalized] {
        set trimmed [string trim $item]
        if {$trimmed ne ""} {
            lappend result $trimmed
        }
    }
    return $result
}

proc set_x3_setup_uncertainty {board_name uncertainty reason} {
    if {$board_name ne "x3"} {
        return
    }

    # x3.xdc names the CPU clock clock_from_mmcm for every X3 clock source.
    set cpu_clock [get_clocks -quiet clock_from_mmcm]
    if {[llength $cpu_clock] != 1} {
        error "X3 CPU clock clock_from_mmcm not found ($reason)"
    }

    set_clock_uncertainty -from $cpu_clock -to $cpu_clock $uncertainty -setup
    puts "Set x3 CPU setup clock uncertainty to $uncertainty ns ($reason)"
}

proc write_physopt_iteration_outputs {work_directory step board_name physopt_uncertainty continue_sweeps {sweep_num 0}} {
    if {$physopt_uncertainty ne ""} {
        set_x3_setup_uncertainty $board_name 0.0 "$step report"
    }

    set checkpoint_file [file join $work_directory phys_opt.dcp]
    set timing_file [file join $work_directory phys_opt_timing.rpt]
    set util_file [file join $work_directory phys_opt_util.rpt]
    set high_fanout_file [file join $work_directory phys_opt_high_fanout.rpt]
    set failing_paths_file [file join $work_directory phys_opt_failing_paths.csv]

    write_checkpoint -force $checkpoint_file
    report_timing_summary -file $timing_file
    report_utilization -file $util_file
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $high_fanout_file
    write_failing_paths_csv $failing_paths_file $timing_file

    # The worker owns every iteration. Only the driver publishes a completed
    # stage and its matching reports after the launcher exits successfully.
    # --snapshot-physopt-from needs the hash after all sweep reports are written.
    # The launch token rejects stale iteration records in reused directories.
    # build.py writes the stage's sidecar only after the whole stage succeeds.
    set launch_file [file join $work_directory phys_opt_launch.json]
    if {$board_name eq "x3" && $step eq "post_place_physopt" && [file exists $launch_file]} {
        set launch_handle [open $launch_file r]
        set launch_json [read $launch_handle]
        close $launch_handle
        if {![regexp {"run_id"\s*:\s*"([a-f0-9]+)"} $launch_json unused run_id]} {
            error "Invalid phys-opt launch token in $launch_file"
        }
        set checkpoint_sha256 [lindex [exec sha256sum $checkpoint_file] 0]
        set iteration_file [file join $work_directory phys_opt_iteration.json]
        set iteration_handle [open ${iteration_file}.tmp w]
        puts $iteration_handle [format {{"schema":"x3_physopt_iteration_v1","run_id":"%s","sweep":%d,"checkpoint_sha256":"%s"}} $run_id $sweep_num $checkpoint_sha256]
        close $iteration_handle
        file rename -force ${iteration_file}.tmp $iteration_file
    }

    puts ""
    puts "  Wrote completed $step iteration output:"
    puts "    $checkpoint_file"

    if {$continue_sweeps && $physopt_uncertainty ne ""} {
        set_x3_setup_uncertainty $board_name $physopt_uncertainty "$step sweep"
    }
}

proc routed_candidate_legal {timing_file {route_only 0}} {
    set route_file [file rootname $timing_file]_route.rpt
    set skew_file [file rootname $timing_file]_bus_skew.rpt
    report_route_status -file $route_file
    report_bus_skew -max_paths 1 -nworst 1 -file $skew_file
    if {$route_only} {return [frost_x3_endpoint_physopt::routing_is_legal $route_file $skew_file]}
    return [frost_x3_endpoint_physopt::candidate_is_legal $timing_file $route_file $skew_file]
}

# Arguments

# Arguments: board_name step directive checkpoint_path retiming ?software_mem_dir? ?x3_place_mode?
if {$argc < 5} {
    puts "Error: Required arguments: board_name step directive checkpoint_path retiming"
    puts "Usage: vivado -mode batch -source build_step.tcl -tclargs <board_name> <step> <directive> <checkpoint_path> <retiming> ?software_mem_dir? ?x3_place_mode?"
    puts ""
    puts "Steps: synth, opt, place, verify_place, quick_route, post_place_physopt, route, post_route_physopt, second_route, post_second_route_physopt, bitstream"
    exit 1
}

set board_name [lindex $argv 0]
set step [lindex $argv 1]
set directive [lindex $argv 2]
set checkpoint_path [lindex $argv 3]
set retiming [lindex $argv 4]
set software_mem_directory ""
set x3_place_mode [lindex $argv 6]
if {$x3_place_mode ne "" && ($board_name ne "x3" || $step ne "place" ||
    $x3_place_mode ni {reference guided})} {
    error "Invalid X3 placement mode: $x3_place_mode"
}

# Add future targets here. Board wrappers, file lists, and constraints follow
# the <board>/<board>_frost conventions below. DDR-capable targets also provide
# a <board>_ddr_bd.tcl script and create_<board>_ddr_bd procedure; targets with
# a NIC transceiver provide a <board>_gty_ip.tcl script and
# create_<board>_gty_ip procedure.
set board_build_configs [dict create \
    x3 [dict create part_number xcux35-vsva1365-3-e has_ddr 1 has_gty 1] \
    vcu118 [dict create part_number xcvu9p-flga2104-2L-e has_ddr 1 has_gty 1] \
]
if {![dict exists $board_build_configs $board_name]} {
    puts "Error: Invalid board name '$board_name'"
    puts "Valid boards: [join [lsort [dict keys $board_build_configs]] {, }]"
    exit 1
}

# Board configuration
set board_build_config [dict get $board_build_configs $board_name]
set fpga_part_number [dict get $board_build_config part_number]
set board_has_ddr [dict get $board_build_config has_ddr]
set board_has_gty [dict get $board_build_config has_gty]
set top_level_module_name ${board_name}_frost
memory_link_stages $board_name

set number_of_parallel_jobs [getenv_default FROST_JOBS 12]
if {![string is integer -strict $number_of_parallel_jobs] || $number_of_parallel_jobs < 1} {
    error "FROST_JOBS must be a positive integer"
}

# frost_launch_ip_runs_isolated RUNS JOBS: launch each IP out-of-context run with its own launch_runs call and its own
# Tcl Store user area. One launch_runs call over all the runs starts the child Vivado sessions in the same second, and
# sessions that share a user area (XILINX_TCLSTORE_USERAREA, or the default per-user one) race on its manifest:
# [Common 17-354] Could not open ... for writing, [Common 17-1257] Failed to create directory. A child inherits
# XILINX_TCLSTORE_USERAREA from this process at launch, so each run gets a fresh private copy of the parent's area (or
# an empty one) under the build directory. The parent's value is restored afterwards, also on failure.
proc frost_launch_ip_runs_isolated {runs jobs} {
    set had_area [info exists ::env(XILINX_TCLSTORE_USERAREA)]
    set parent_area ""
    if {$had_area} {
        set parent_area $::env(XILINX_TCLSTORE_USERAREA)
    }
    set run_areas [dict create]
    foreach run $runs {
        set area [file normalize [file join [pwd] tclstore_ip $run]]
        file delete -force $area
        file mkdir $area
        if {$parent_area ne "" && [file isdirectory $parent_area]} {
            foreach entry [glob -nocomplain -directory $parent_area *] {
                file copy -force $entry $area
            }
        }
        dict set run_areas $run $area
    }
    try {
        foreach run $runs {
            set ::env(XILINX_TCLSTORE_USERAREA) [dict get $run_areas $run]
            launch_runs $run -jobs $jobs
        }
    } finally {
        if {$had_area} {
            set ::env(XILINX_TCLSTORE_USERAREA) $parent_area
        } else {
            unset -nocomplain ::env(XILINX_TCLSTORE_USERAREA)
        }
    }
}

# Directories

# build.py sets the working directory.
set work_directory [pwd]
set script_directory [file dirname [file normalize [info script]]]
set project_root_directory [file dirname $script_directory/../../../]
set board_specific_directory [file join $project_root_directory boards/$board_name]
source [file join $script_directory ddr_isolation.tcl]
source [file join $script_directory nic_recovery.tcl]
set rtl_file_list [file join $board_specific_directory ${board_name}_frost.f]
set constraints_file [file join $board_specific_directory constr/${board_name}.xdc]
set vector_constraints_file [file join $board_specific_directory constr/${board_name}_vector.xdc]
set rvy_vector_constraints_file [file join $board_specific_directory constr/${board_name}_rvy_vector.xdc]
set cluster_constraints_file [file join $board_specific_directory constr/${board_name}_cluster_slr1.xdc]
if {$argc >= 6} {
    set software_mem_directory [file normalize [lindex $argv 5]]
} else {
    set software_mem_directory [file join $project_root_directory sw/apps/hello_world]
}

puts "=========================================="
puts "Board: $board_name"
puts "Step: $step"
puts "Directive: $directive"
puts "FPGA Part: $fpga_part_number"
puts "Work directory: $work_directory"
puts "Software memory directory: $software_mem_directory"
if {$checkpoint_path ne ""} {
    puts "Input checkpoint: $checkpoint_path"
}
puts "=========================================="

# Step execution

if {$step eq "synth"} {
    # Synthesis
    set_param general.maxThreads 32
    # Remove any project directory and temporary IP Tcl Store areas left by an
    # interrupted or preserved synthesis step so create_ip_run starts clean.
    file delete -force $work_directory/vivado_proj
    file delete -force $work_directory/tclstore_ip
    create_project -part $fpga_part_number -force tmp_proj $work_directory/vivado_proj
    set_property IP_OUTPUT_REPO $work_directory/vivado_proj/ip_cache [current_project]

    # Create IP cores
    create_ip -name jtag_axi -vendor xilinx.com -library ip -version 1.2 -module_name jtag_axi_0
    set_property -dict [list \
        CONFIG.PROTOCOL {2} \
        CONFIG.M_AXI_DATA_WIDTH {32} \
        CONFIG.M_AXI_ADDR_WIDTH {32} \
    ] [get_ips jtag_axi_0]

    # The 512 KiB window holds the 256 KiB low BRAM and, in its upper half, the
    # loader's command word (boards/xilinx_bram_loader.sv).
    create_ip -name axi_bram_ctrl -vendor xilinx.com -library ip -version 4.1 -module_name axi_bram_ctrl_0
    set_property -dict [list \
        CONFIG.PROTOCOL {AXI4LITE} \
        CONFIG.SINGLE_PORT_BRAM {1} \
        CONFIG.MEM_DEPTH {131072} \
    ] [get_ips axi_bram_ctrl_0]

    if {$board_has_gty} {
        # The board's transceiver wizard cores (on X3 the NIC's and the CPU
        # clock's); the board top's transceiver wrappers instantiate them.
        # FROST_GTY_RX_EQ selects the NIC's receive equalizer (LPM by
        # default, or DFE).
        source [file join [file dirname [info script]] ${board_name}_gty_ip.tcl]
        set create_gty_ip_proc create_${board_name}_gty_ip
        $create_gty_ip_proc [getenv_default FROST_GTY_RX_EQ LPM]
    }

    generate_target all [get_ips]
    # Project mode has no synth_ip (CRITICAL WARNING Vivado 12-5447). Each IP gets its out-of-context
    # run instead (create_ip_run, launch_runs, wait_on_run); the run leaves the IP's synthesized
    # checkpoint beside the IP, which synth_design links below.
    set ip_synth_runs [list]
    foreach ip_core [get_ips] {
        set ip_core_name [get_property NAME $ip_core]
        set ip_core_xci [get_files -all ${ip_core_name}.xci]
        set ip_synth_run ${ip_core_name}_synth_1
        if {[llength [get_runs -quiet $ip_synth_run]] == 0} {
            create_ip_run $ip_core_xci
        }
        if {[llength [get_runs -quiet $ip_synth_run]] != 1} {
            error "IP synthesis run $ip_synth_run was not created"
        }
        lappend ip_synth_runs $ip_synth_run
    }
    if {[llength $ip_synth_runs]} {
        set ip_synth_error ""
        try {
            for {set first 0} {$first < [llength $ip_synth_runs]} {incr first $number_of_parallel_jobs} {
                set launched {}
                try {
                    foreach run [lrange $ip_synth_runs $first [expr {$first + $number_of_parallel_jobs - 1}]] {
                        frost_launch_ip_runs_isolated [list $run] 1
                        lappend launched $run
                    }
                } finally {
                    foreach ip_synth_run $launched {
                        if {[catch {
                            wait_on_run $ip_synth_run
                            if {[get_property PROGRESS [get_runs $ip_synth_run]] ne "100%" ||
                                [get_property STATUS [get_runs $ip_synth_run]] ne "synth_design Complete!"} {
                                error "IP synthesis run $ip_synth_run did not complete: [get_property STATUS [get_runs $ip_synth_run]]"
                            }
                        } reason] && $ip_synth_error eq ""} {
                            set ip_synth_error $reason
                        }
                    }
                }
                if {$ip_synth_error ne ""} {error $ip_synth_error}
            }
        } finally {
            file delete -force [file join [pwd] tclstore_ip]
        }
    }

    if {$board_has_ddr} {
        # The board BD script builds its memory controller, SmartConnect, and
        # JTAG loader. The board top instantiates the generated ddr_subsys wrapper.
        source [file join [file dirname [info script]] ${board_name}_ddr_bd.tcl]
        set create_ddr_bd_proc create_${board_name}_ddr_bd
        $create_ddr_bd_proc
        # Synthesize BD children globally without out-of-context runs for the block design.
        set_property synth_checkpoint_mode None [get_files ddr_subsys.bd]
        generate_target all [get_files ddr_subsys.bd]
        set ddr_subsys_wrapper [make_wrapper -files [get_files ddr_subsys.bd] -top]
        add_files -norecurse $ddr_subsys_wrapper
    }

    set rtl_source_files [list]
    set rtl_include_dirs [get_property include_dirs [current_fileset]]
    foreach item [flatten_rtl_file_list $rtl_file_list $project_root_directory] {
        if {[string match {+incdir+*} $item]} {
            lappend rtl_include_dirs [string range $item 8 end]
        } elseif {[lsearch -exact $rtl_source_files $item] < 0} {
            lappend rtl_source_files $item
        }
    }
    set_property include_dirs [lsort -unique $rtl_include_dirs] [current_fileset]

    # Enable Xilinx primitives and Vivado initialization only in this flow.
    set current_verilog_defines [get_property verilog_define [current_fileset]]
    if {$current_verilog_defines eq ""} {
        set current_verilog_defines [list]
    }
    set pre_existing_define_names [list]
    foreach existing_define $current_verilog_defines {
        lappend pre_existing_define_names [lindex [split $existing_define =] 0]
    }
    # The vector FP read schedule is a numeric option. An explicit empty
    # setting must fail before the Verilog preprocessor runs.
    set rolling 1
    if {[info exists ::env(FROST_VEC_FP_ROLLING)]} {
        set rolling $::env(FROST_VEC_FP_ROLLING)
    }
    if {$rolling ni {0 1}} {
        error "FROST_VEC_FP_ROLLING requires an explicit 0 or 1"
    }
    set rolling_define FROST_VEC_FP_ROLLING=$rolling
    foreach existing_define $current_verilog_defines {
        if {[regexp {^FROST_VEC_FP_ROLLING($|=)} $existing_define] &&
            $existing_define ne $rolling_define} {
            error "Conflicting or invalid FROST_VEC_FP_ROLLING definition"
        }
    }
    if {[lsearch -exact $current_verilog_defines $rolling_define] < 0} {
        lappend current_verilog_defines $rolling_define
    }
    foreach define_name {FROST_XILINX_PRIMS FROST_VIVADO_SYNTH} {
        if {[lsearch -exact $current_verilog_defines $define_name] < 0} {
            lappend current_verilog_defines $define_name
        }
    }
    set matrix_supported [expr {
        ($board_name eq "x3" && [getenv_default FROST_VECTOR 1] eq "1") ||
        ($board_name eq "vcu118" && [vcu118_vector_enabled] eq "1" &&
         [getenv_default FROST_VLEN 256] in {128 256 512})
    }]
    # Apply the same package options to every compilation unit. Each takes 0 or 1
    # from the environment, or its default when unset, as build.py records it. A
    # definition already in the fileset must agree.
    foreach {name default} {FROST_ZFBFMIN 1 FROST_VECTOR_ZVFBFMIN 1
                            FROST_VECTOR_ZVFBFWMA 1 FROST_VECTOR_BF16_ROLLING 1
                            FROST_VECTOR_ZVFH 1 FROST_VECTOR_DOT4 1
                            FROST_DOT_FP_PAIR 1 FROST_VEC_EARLY_LOAD 1
                            FROST_VEC_STRIDE_SPAN 1 FROST_VEC_FAST_TURN 1
                            FROST_VEC_SUM_UNIT 1
                            FROST_VECTOR_ZVVM_STATE 0 FROST_VECTOR_ZVVM_TILE 1
                            FROST_VECTOR_ZVVM_INT 1 FROST_VECTOR_ZVVM_BF16 1} {
        set value $default
        set matrix [string match FROST_VECTOR_ZVVM_* $name]
        if {$matrix && !$matrix_supported} {
            set value 0
        }
        if {$name eq "FROST_VECTOR_BF16_ROLLING"} {
            set value [expr {[lsearch -exact $current_verilog_defines FROST_VECTOR_ZVFBFMIN=1] >= 0 ? 1 : 0}]
        }
        if {[info exists ::env($name)]} {
            set value $::env($name)
        }
        if {$value ni {0 1}} {error "$name must be 0 or 1"}
        if {$matrix && !$matrix_supported && $value eq "1"} {
            error "$name requires a vector unit at VLEN 128, 256 or 512"
        }
        foreach old $current_verilog_defines {
            if {[lindex [split $old =] 0] eq $name && $old ne "$name=$value"} {
                error "Conflicting or invalid $name definition"
            }
        }
        if {[lsearch -exact $current_verilog_defines "$name=$value"] < 0} {
            lappend current_verilog_defines "$name=$value"
        }
    }
    if {$board_has_ddr} {
        set ddr_capacity_log2 [getenv_default FROST_DDR_CAPACITY_LOG2_BYTES ""]
        if {![string is integer -strict $ddr_capacity_log2] ||
            $ddr_capacity_log2 < 30 || $ddr_capacity_log2 > 37} {
            error "FROST_DDR_CAPACITY_LOG2_BYTES must match the board's 1-128 GiB DDR map"
        }
        set capacity_define FROST_DDR_CAPACITY_LOG2_BYTES=$ddr_capacity_log2
        foreach existing_define $current_verilog_defines {
            if {[string match FROST_DDR_CAPACITY_LOG2_BYTES=* $existing_define] &&
                $existing_define ne $capacity_define} {
                error "Vivado already has a conflicting FROST DDR capacity define"
            }
        }
        if {[lsearch -exact $current_verilog_defines $capacity_define] < 0} {
            lappend current_verilog_defines $capacity_define
        }
    }
    # build.py --rvy exports FROST_RVY=1 for the RVY design and leaves it unset
    # otherwise. The design is RVY whenever the macro is defined, so it is
    # defined only as 1 and never as 0. The board uses the internal tag setup
    # (the tag controller), so FROST_RVY_EXTERNAL_TAGS is never defined here.
    set rvy [getenv_default FROST_RVY 0]
    if {$rvy ne "0" && $rvy ne "1"} {
        error "FROST_RVY must be 1 or unset (got '$rvy')"
    }
    foreach existing_define $current_verilog_defines {
        if {[string match FROST_RVY=* $existing_define] || $existing_define eq "FROST_RVY"} {
            if {$rvy ne "1" || $existing_define ne "FROST_RVY=1"} {
                error "Vivado already has a conflicting FROST_RVY define"
            }
        }
    }
    if {$rvy eq "1"} {
        if {[lsearch -exact $current_verilog_defines FROST_RVY=1] < 0} {
            lappend current_verilog_defines FROST_RVY=1
        }
        puts "RVY design (define FROST_RVY=1)"
    }
    # build.py --rvy-hybrid also exports FROST_RVY_HYBRID=1 for the Zyhybrid
    # design, defined like FROST_RVY: only as 1, and only with FROST_RVY.
    set rvy_hybrid [getenv_default FROST_RVY_HYBRID 0]
    if {$rvy_hybrid ne "0" && $rvy_hybrid ne "1"} {
        error "FROST_RVY_HYBRID must be 1 or unset (got '$rvy_hybrid')"
    }
    if {$rvy_hybrid eq "1" && $rvy ne "1"} {
        error "FROST_RVY_HYBRID=1 needs FROST_RVY=1"
    }
    foreach existing_define $current_verilog_defines {
        if {[string match FROST_RVY_HYBRID=* $existing_define] ||
            $existing_define eq "FROST_RVY_HYBRID"} {
            if {$rvy_hybrid ne "1" || $existing_define ne "FROST_RVY_HYBRID=1"} {
                error "Vivado already has a conflicting FROST_RVY_HYBRID define"
            }
        }
    }
    if {$rvy_hybrid eq "1"} {
        if {[lsearch -exact $current_verilog_defines FROST_RVY_HYBRID=1] < 0} {
            lappend current_verilog_defines FROST_RVY_HYBRID=1
        }
        puts "Zyhybrid design (define FROST_RVY_HYBRID=1)"
    }
    # A purecap-only design has no integer pointer mode for the shortcut.
    # No build option sets it, but the fileset may already have it.
    foreach existing_define $current_verilog_defines {
        if {$rvy eq "1" && $rvy_hybrid eq "0" &&
            [regexp {^FROST_MOV_LOAD_STEER($|=)} $existing_define] &&
            $existing_define ne "FROST_MOV_LOAD_STEER=0"} {
            error "In a purecap-only build FROST_RVY=1 cannot be built with FROST_MOV_LOAD_STEER=1"
        }
    }
    # build.py --debug-ila compiles the fetch ILA mirrors in.
    if {[getenv_default FROST_DEBUG_ILA 0] eq "1" &&
        [lsearch -exact $current_verilog_defines FROST_DEBUG_FETCH_ILA] < 0} {
        lappend current_verilog_defines FROST_DEBUG_FETCH_ILA
    }
    # On targets without matching hardware, omit default read-ahead or
    # packed-dot macros unless explicitly set in the environment or already
    # present on the fileset, so cpu_ooo auto-gates defaults while still
    # rejecting explicit incompatible overrides.
    set fp_supported [expr {
        ($board_name eq "x3" && [getenv_default FROST_VECTOR 1] eq "1") ||
        ($board_name eq "vcu118" && [vcu118_vector_enabled] eq "1" &&
         [getenv_default FROST_VLEN 256] in {256 512})}]
    # VLEN 512 has an optional four-lane integer multiplier.
    set mul_define ""
    if {$board_name eq "vcu118" && [vcu118_vector_enabled] eq "1" &&
        [getenv_default FROST_VLEN 256] eq "512"} {
        set lanes 8
        if {[info exists ::env(FROST_VEC_MUL_LANES)]} {
            set lanes $::env(FROST_VEC_MUL_LANES)
        }
        if {$lanes ni {4 8}} {error "FROST_VEC_MUL_LANES must be 4 or 8"}
        set mul_define "FROST_VEC_MUL_LANES=$lanes"
    } elseif {[info exists ::env(FROST_VEC_MUL_LANES)]} {
        error "FROST_VEC_MUL_LANES requires VLEN 512"
    }
    foreach old $current_verilog_defines {
        if {[lindex [split $old =] 0] eq "FROST_VEC_MUL_LANES" && $old ne $mul_define} {
            error "Conflicting or invalid FROST_VEC_MUL_LANES definition"
        }
    }
    if {$mul_define ne "" && [lsearch -exact $current_verilog_defines $mul_define] < 0} {
        lappend current_verilog_defines $mul_define
    }
    set effective_dot4 [expr {[lsearch -exact $current_verilog_defines FROST_VECTOR_DOT4=1] >= 0}]
    foreach {opt_name supported} [list \
        FROST_VEC_FP_ROLLING $fp_supported \
        FROST_DOT_FP_PAIR [expr {$fp_supported && $effective_dot4}] \
        FROST_VECTOR_BF16_ROLLING $fp_supported] {
        if {!$supported &&
            ![info exists ::env($opt_name)] &&
            [lsearch -exact $pre_existing_define_names $opt_name] < 0} {
            set idx [lsearch -exact $current_verilog_defines "${opt_name}=1"]
            if {$idx >= 0} {
                set current_verilog_defines [lreplace $current_verilog_defines $idx $idx]
            }
        }
    }
    set_property verilog_define $current_verilog_defines [current_fileset]

    read_verilog {*}$rtl_source_files
    read_mem [file join $software_mem_directory sw.mem]
    read_mem [file join $software_mem_directory sw_imem_even_cold.mem]
    read_mem [file join $software_mem_directory sw_imem_odd_cold.mem]
    read_mem [file join $software_mem_directory sw_imem_even_frontend_hot.mem]
    read_mem [file join $software_mem_directory sw_imem_odd_frontend_hot.mem]
    read_mem [file join $software_mem_directory sw_imem_even_sideband.mem]
    read_mem [file join $software_mem_directory sw_imem_odd_sideband.mem]
    read_mem [file join $software_mem_directory sw_imem_even_compressed.mem]
    read_mem [file join $software_mem_directory sw_imem_odd_compressed.mem]
    # One scalar LUTRAM overlay image per sideband predicate and parity bank.
    foreach scalar_replica [list is_compressed_lo is_compressed_hi even_local_pair_valid \
                                 pairable_native_lo pairable_compressed_hi pairable_native_hi \
                                 slot2_start_valid_lo] {
        read_mem [file join $software_mem_directory sw_imem_even_${scalar_replica}.mem]
        read_mem [file join $software_mem_directory sw_imem_odd_${scalar_replica}.mem]
    }
    read_xdc $constraints_file
    if {$board_name eq "vcu118" && [vcu118_vector_enabled] eq "1"} {
        read_xdc $vector_constraints_file
        if {[rvy_vector_enabled]} {read_xdc $rvy_vector_constraints_file}
    }
    set_property top $top_level_module_name [current_fileset]

    set synth_args [list -top $top_level_module_name -part $fpga_part_number -directive $directive]
    if {$retiming eq "1"} {
        lappend synth_args -global_retiming on
    }
    set vector_enabled 0
    # X3 uses its top-level VLEN default. VCU118 can override it below.
    set vector_vlen 256
    if {$board_name eq "x3"} {
        set normal_fetch_lines [getenv_default FROST_NORMAL_FETCH_LINES 256]
        if {$normal_fetch_lines ni {256 512}} {
            error "FROST_NORMAL_FETCH_LINES must be 256 or 512"
        }
        if {$normal_fetch_lines ne "256"} {
            lappend synth_args -generic NORMAL_FETCH_LINES=$normal_fetch_lines
        }
        # build.py --no-vector exports FROST_VECTOR=0. The board top includes
        # the vector unit by default.
        set vector_enabled [getenv_default FROST_VECTOR 1]
        if {$vector_enabled ni {0 1}} {
            error "FROST_VECTOR must be 0 or 1 (got '$vector_enabled')"
        }
        if {!$vector_enabled} {
            lappend synth_args -generic VECTOR=0 -generic VECTOR_ADVERTISE=0
            puts "X3 vector unit omitted (VECTOR=0, VECTOR_ADVERTISE=0)"
        }
    }
    # build.py --cpu-clock-div exports FROST_CPU_CLK_DIV as the board's CPU_CLK_DIV.
    # It selects the GTY or MMCM clock division and the software clock frequency.
    set cpu_clk_div [getenv_default FROST_CPU_CLK_DIV 1]
    if {$cpu_clk_div ne "1"} {
        lappend synth_args -generic CPU_CLK_DIV=$cpu_clk_div
        puts "CPU clock divider $cpu_clk_div (generic CPU_CLK_DIV)"
    }
    # build.py --cpu-clock-hz exports FROST_VCU118_CPU_CLK_HZ for a VCU118 CPU
    # clock other than the build's rated one and leaves it unset otherwise; the
    # board top takes it as CPU_CLK_HZ, which sets the MMCM and the UART and
    # timer rates. Without it the vector build sets its own CPU_CLK_HZ below,
    # the only one it has without RVY.
    set vcu118_cpu_clk_hz [getenv_default FROST_VCU118_CPU_CLK_HZ ""]
    if {$vcu118_cpu_clk_hz ne ""} {
        if {$board_name ne "vcu118" || ![string is integer -strict $vcu118_cpu_clk_hz]} {
            error "FROST_VCU118_CPU_CLK_HZ is a VCU118 clock in Hz (got '$vcu118_cpu_clk_hz' for $board_name)"
        }
        if {[vcu118_vector_enabled] eq "1" && [getenv_default FROST_RVY 0] ne "1"} {
            error "FROST_VCU118_CPU_CLK_HZ is for the scalar build; the vector build's CPU clock is fixed"
        }
        lappend synth_args -generic CPU_CLK_HZ=$vcu118_cpu_clk_hz
        puts "VCU118 CPU clock $vcu118_cpu_clk_hz Hz (generic CPU_CLK_HZ)"
    }
    # Profiling counters are a build option: build.py --perf-counters exports
    # FROST_PERF_COUNTERS and the board top takes it as PERF_COUNTERS.
    set perf_counters [getenv_default FROST_PERF_COUNTERS 0]
    if {$perf_counters ne "0" && $perf_counters ne "1"} {
        puts "Error: FROST_PERF_COUNTERS must be 0 or 1 (got '$perf_counters')"
        exit 1
    }
    if {$perf_counters eq "1"} {
        lappend synth_args -generic PERF_COUNTERS=1
        puts "Profiling counters included (generic PERF_COUNTERS)"
    }
    if {$board_name eq "vcu118"} {
        set misaligned_hw [getenv_default FROST_MISALIGNED_HW 1]
        if {$misaligned_hw ni {0 1}} {
            error "FROST_MISALIGNED_HW must be 0 or 1 (got '$misaligned_hw')"
        }
        if {$misaligned_hw eq "0"} {
            lappend synth_args -generic MISALIGNED_HW=0
        }
        set vector_enabled [vcu118_vector_enabled]
        if {$vector_enabled} {
            set vector_clock_hz $vcu118_cpu_clk_hz
            if {$vector_clock_hz eq ""} {
                set clock_file [open [file join $script_directory .. common vcu118_vector_cpu_clock_hz.txt] r]
                set vector_clock_hz [string trim [read $clock_file]]
                close $clock_file
                lappend synth_args -generic CPU_CLK_HZ=$vector_clock_hz
            }
            lappend synth_args -generic VECTOR=1 -generic VECTOR_ADVERTISE=1
            # build.py --vlen exports FROST_VLEN; the board top's default is 256.
            set vector_vlen [getenv_default FROST_VLEN 256]
            if {$vector_vlen ni {128 256 512}} {
                error "FROST_VLEN must be 128, 256 or 512 (got '$vector_vlen')"
            }
            if {$vector_vlen != 256} {
                lappend synth_args -generic VLEN=$vector_vlen
            }
            puts "VCU118 vector unit included (CPU_CLK_HZ=$vector_clock_hz, VECTOR=1, VLEN=$vector_vlen, VECTOR_ADVERTISE=1)"
        }
    }
    # build.py resolves the board default and omits this generic on scalar builds.
    set fp_lanes [getenv_default FROST_VECTOR_FP_LANES ""]
    if {$fp_lanes ne ""} {
        if {!$vector_enabled} {
            error "FROST_VECTOR_FP_LANES requires the vector unit"
        }
        if {$fp_lanes ni {2 4} ||
            ($board_name eq "vcu118" && $vector_vlen == 128 && $fp_lanes != 2)} {
            error "FROST_VECTOR_FP_LANES must be 2 at VLEN 128 or 2 or 4 at VLEN 256 or 512"
        }
        lappend synth_args -generic VECTOR_FP_LANES=$fp_lanes
    }
    set link_stages [memory_link_stages $board_name]
    if {$link_stages ne "0"} {
        lappend synth_args -generic MEMORY_LINK_STAGES=$link_stages
        puts "Cluster memory links use $link_stages register stage(s) (generic MEMORY_LINK_STAGES)"
    }
    if {[cluster_split_enabled $board_name]} {
        # Payload stages have no reset or enable, so by default synthesis maps
        # chains of three or more into shift-register LUTs. A link's chain can
        # include one plain register at each end. Keep all of it as registers.
        lappend synth_args -shreg_min_size [expr {$link_stages + 3}]
    }
    # A name used before its declaration becomes an implicit net. Verilator
    # binds the later declaration, but inside a generate block Vivado gives the
    # use its own net, so either the use or the declaration is left undriven.
    # Top-level synthesis rejects implicit nets (Synth 8-11241), names used
    # before their declarations (Synth 8-6901), and generated primitive inputs
    # on an undriven net (Synth 8-605). Standalone IP runs have finished,
    # but block-design logic synthesized with the top also sees these guards.
    set_msg_config -id {Synth 8-11241} -new_severity ERROR
    set_msg_config -id {Synth 8-6901} -new_severity ERROR
    set_msg_config -id {Synth 8-605} -new_severity ERROR
    # Out-of-range indices can become don't-cares in synthesis even when
    # simulation truncates the index to the intended vector width.
    set_msg_config -id {Synth 8-324} -new_severity ERROR
    # Reject inferred latches and nets with multiple drivers.
    set_msg_config -id {Synth 8-327} -new_severity ERROR
    set_msg_config -id {Synth 8-6859} -new_severity ERROR
    set_msg_config -id {Synth 8-3352} -new_severity ERROR
    synth_design {*}$synth_args

    # Also check for latch primitives inside the X3 and VCU118 subsystems.
    set latches [get_cells -quiet -hierarchical -filter {
        IS_PRIMITIVE && (REF_NAME =~ "LDCE*" || REF_NAME =~ "LDPE*") &&
        (NAME =~ "subsystem/*" || NAME =~ "u_frost_subsystem/*")
    }]
    if {[llength $latches]} {
        error "Unexpected latch in FROST subsystem: [lindex $latches 0]"
    }
    if {$board_name eq "x3"} {
        source [file join $board_specific_directory constr/cpu_clock_boundary.tcl]
    }
    if {$board_name eq "vcu118"} {
        source [file join $board_specific_directory constr/vcu118_cdc.tcl]
    }
    if {$board_name in {x3 vcu118}} {
        frost_ddr::check $board_name link
        frost_nic::check $board_name link
    }
    source [file join $script_directory vector_register_ram.tcl]
    # Both board tops instantiate a single hart.
    frost_vector_register_ram::check $vector_enabled $vector_vlen 1

    if {[getenv_default FROST_DEBUG_ILA 0] eq "1"} {
        frost_insert_fetch_ila main_clock [getenv_default FROST_DEBUG_ILA_DEPTH 4096]
    }

    # Save after the timing report, as the opt step explains.
    report_timing_summary -file $work_directory/post_synth_timing.rpt
    write_checkpoint -force $work_directory/post_synth.dcp
    report_utilization -file $work_directory/post_synth_util.rpt
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $work_directory/post_synth_high_fanout.rpt
    write_failing_paths_csv $work_directory/post_synth_failing_paths.csv $work_directory/post_synth_timing.rpt

    puts "** DONE — synthesis complete with directive: $directive"

} elseif {$step eq "opt"} {
    # Logic optimization
    if {$checkpoint_path eq ""} {
        puts "Error: opt step requires checkpoint_path"
        exit 1
    }
    frost_open_checkpoint $checkpoint_path
    if {$board_name eq "vcu118"} {
        read_xdc $constraints_file
        if {[vcu118_vector_enabled] eq "1"} {
            read_xdc $vector_constraints_file
            if {[rvy_vector_enabled]} {read_xdc $rvy_vector_constraints_file}
        }
        check_vector_floorplan
        if {[cluster_split_enabled $board_name]} {
            read_xdc $cluster_constraints_file
            check_cluster_floorplan
        }
    }

    # build.py --debug-ila: the synthesis step defined the fetch ILA;
    # instantiate it (and the debug hub) before optimization.
    if {[getenv_default FROST_DEBUG_ILA 0] eq "1" && [llength [get_debug_cores -quiet]] > 0} {
        implement_debug_core
        puts "Fetch ILA implemented: [llength [get_debug_cores]] debug core(s)"
    }

    opt_design -directive $directive
    if {$board_name in {x3 vcu118}} {
        frost_ddr::check $board_name opt
        frost_nic::check $board_name opt
    }

    # Save after the timing report, which brings the derived clocks up to
    # date. Reopening a checkpoint saved without them, Vivado applies
    # x3.xdc's rename of the CPU clock before it derives the transceiver
    # clocks, so clock_from_mmcm and the constraints that name it are lost.
    report_timing_summary -file $work_directory/post_opt_timing.rpt
    write_checkpoint -force $work_directory/post_opt.dcp
    report_utilization -file $work_directory/post_opt_util.rpt
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $work_directory/post_opt_high_fanout.rpt
    write_failing_paths_csv $work_directory/post_opt_failing_paths.csv $work_directory/post_opt_timing.rpt

    puts "** DONE — opt_design complete with directive: $directive"

} elseif {$step eq "place"} {
    # Placement
    if {$checkpoint_path eq ""} {
        puts "Error: place step requires checkpoint_path"
        exit 1
    }
    # Delete audits written by the diagnostic pin-swap and flush-guidance
    # helpers; the production place step never runs those helpers.
    file delete $work_directory/post_place_pin_swap_audit.txt
    file delete $work_directory/post_place_flush_guidance_audit.tcldict
    frost_open_checkpoint $checkpoint_path
    if {$board_name eq "vcu118"} {
        read_xdc $constraints_file
        if {[vcu118_vector_enabled] eq "1"} {
            read_xdc $vector_constraints_file
            if {[rvy_vector_enabled]} {read_xdc $rvy_vector_constraints_file}
        }
        check_vector_floorplan
        if {[cluster_split_enabled $board_name]} {
            read_xdc $cluster_constraints_file
            check_cluster_floorplan
        }
    }

    # Optional UG904 CELL_BLOAT_FACTOR for wire-dense hierarchies. Enable with
    # FROST_PLACE_CELL_BLOAT=LOW/MEDIUM/HIGH; FROST_PLACE_CELL_BLOAT_CELLS
    # overrides the default integer-RS hotspot glob.
    set cell_bloat [string toupper [getenv_default FROST_PLACE_CELL_BLOAT ""]]
    if {$cell_bloat ne ""} {
        if {[lsearch -exact {LOW MEDIUM HIGH} $cell_bloat] < 0} {
            puts "Error: FROST_PLACE_CELL_BLOAT must be LOW, MEDIUM, or HIGH (got '$cell_bloat')"
            exit 1
        }
        set bloat_patterns [split_env_list [getenv_default FROST_PLACE_CELL_BLOAT_CELLS "*u_tomasulo/u_int_rs"]]
        foreach bloat_pattern $bloat_patterns {
            set bloat_cells [get_cells -quiet -hierarchical -filter "NAME =~ $bloat_pattern"]
            if {[llength $bloat_cells] == 0} {
                puts "WARNING: FROST_PLACE_CELL_BLOAT pattern '$bloat_pattern' matched no cells"
                continue
            }
            set_property CELL_BLOAT_FACTOR $cell_bloat $bloat_cells
            puts "Set CELL_BLOAT_FACTOR $cell_bloat on [llength $bloat_cells] cell(s) matching '$bloat_pattern'"
        }
    }

    # Vary setup uncertainty to generate placements and ease packing. build.py
    # uses 0.050 ns steps from 0.500 ns; published checkpoints and scores use zero.
    set x3_place_seed_baseline_uncertainty 0.5
    set x3_place_baseline_uncertainty 0.0
    set x3_place_uncertainty [getenv_default FROST_PLACE_SETUP_UNCERTAINTY $x3_place_seed_baseline_uncertainty]
    set_x3_setup_uncertainty $board_name $x3_place_uncertainty "place overconstraint"

    # Use the same thread count and scoring checkpoint sequence for these
    # three seeds, including the additional seed in build.py.
    set reopen_x3_place_seed [expr {
        $board_name eq "x3" &&
        (($directive eq "ExtraNetDelay_high" &&
          abs(double($x3_place_uncertainty) - double($x3_place_seed_baseline_uncertainty)) < 1.0e-9) ||
         ($directive eq "ExtraPostPlacementOpt" &&
          (abs(double($x3_place_uncertainty) - 0.450) < 1.0e-9 ||
           abs(double($x3_place_uncertainty) - 0.425) < 1.0e-9)))
    }]
    if {$reopen_x3_place_seed} {
        set_param general.maxThreads 8
    }

    if {$x3_place_mode ne ""} {
        source [file join $script_directory x3_place.tcl]
        if {$x3_place_mode eq "guided"} {
            set_x3_setup_uncertainty $board_name $x3_place_baseline_uncertainty "measure local floorplan choices"
        }
        frost_x3_place::prepare $x3_place_mode $work_directory
        if {$x3_place_mode eq "guided"} {
            set_x3_setup_uncertainty $board_name $x3_place_uncertainty "final placement guidance"
        }
    }

    # Physical controls must be applied before this single placement pass.
    place_design -directive $directive

    if {$x3_place_mode eq "guided"} {
        frost_x3_place::verify $work_directory
        report_drc -ruledecks placer_checks -file $work_directory/post_place_drc.rpt
    }

    # Restore the scoring uncertainty before writing reports.
    # Derived jitter and existing CDC/IP constraints remain active.
    set_x3_setup_uncertainty $board_name $x3_place_baseline_uncertainty "real post-place scoring"

    if {$reopen_x3_place_seed} {
        write_checkpoint -force $work_directory/post_place.dcp
        close_design
        frost_open_checkpoint $work_directory/post_place.dcp
        set_x3_setup_uncertainty $board_name $x3_place_baseline_uncertainty "clean-reopen place scoring"
    }
    write_checkpoint -force $work_directory/post_place.dcp
    report_timing_summary -file $work_directory/post_place_timing.rpt
    report_utilization -file $work_directory/post_place_util.rpt
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $work_directory/post_place_high_fanout.rpt
    write_failing_paths_csv $work_directory/post_place_failing_paths.csv $work_directory/post_place_timing.rpt
    # build.py rejects congestion at the configured level (default 5).
    # This report omits windows below 5; an empty list does not mean zero congestion.
    report_design_analysis -congestion -file $work_directory/post_place_congestion.rpt
    if {$board_name eq "x3"} {
        source [file join $script_directory x3_post_place_gate.tcl]
        frost_x3_post_place_gate::write $work_directory
    }
    # The checkpoint and reports above remain for diagnosis if this fails.
    if {$board_name eq "vcu118" && [cluster_split_enabled $board_name]} {
        check_cluster_crossings
    }

    puts "** DONE — place_design complete with directive: $directive"

} elseif {$step eq "verify_place"} {
    # A separate Vivado process checks the final placement's stored constraints.
    # Do not reset uncertainty or modify the checkpoint in this verification.
    if {$board_name ne "x3" || $checkpoint_path eq ""} {
        error "verify_place requires an X3 placement checkpoint"
    }
    frost_open_checkpoint $checkpoint_path
    source [file join $script_directory x3_place.tcl]
    frost_x3_place::verify $work_directory
    source [file join $script_directory x3_post_place_gate.tcl]
    frost_x3_post_place_gate::write $work_directory
    report_timing_summary -file $work_directory/post_place_verification_timing.rpt
    report_route_status -file $work_directory/post_place_route_status.rpt
    puts "** DONE — verified unchanged post-place checkpoint"

} elseif {$step eq "quick_route"} {
    # X3 seed-ranking probe, not a pipeline step. Clear the overconstraint and
    # run the cheapest route for its reports only; build.py still promotes the
    # unrouted post_place.dcp.
    if {$checkpoint_path eq ""} {
        puts "Error: quick_route step requires checkpoint_path"
        exit 1
    }
    open_timing_checkpoint $checkpoint_path $work_directory

    if {$board_name eq "x3"} {
        set_clock_uncertainty -from clock_from_mmcm -to clock_from_mmcm 0.0 -setup
    }
    route_design -directive RuntimeOptimized

    report_route_status -file $work_directory/quick_route_status.rpt
    report_timing_summary -file $work_directory/quick_route_timing.rpt
    report_design_analysis -congestion -file $work_directory/quick_route_congestion.rpt

    puts "** DONE — quick_route probe complete"

} elseif {[string match "post_place_physopt*" $step] || [string match "post_route_physopt*" $step] || [string match "post_second_route_physopt*" $step]} {
    # Use the stage's sweep order and ignore the caller's directive. Repeat
    # while a sweep improves setup or restores legality, keeping the best
    # checkpoint in the private worker.
    if {$checkpoint_path eq ""} {
        puts "Error: $step step requires checkpoint_path"
        exit 1
    }
    open_timing_checkpoint $checkpoint_path $work_directory

    # Post-place phys-opt defaults to 0.5 ns added setup uncertainty; post-route
    # defaults to zero so closure decisions use real constraints.
    # FROST_PHYSOPT_SETUP_UNCERTAINTY overrides these defaults. Promoted reports
    # and checkpoints always use zero added uncertainty.
    if {$step eq "post_place_physopt"} {
        set physopt_uncertainty_default 0.5
    } else {
        set physopt_uncertainty_default 0.0
    }
    set physopt_uncertainty [getenv_default FROST_PHYSOPT_SETUP_UNCERTAINTY $physopt_uncertainty_default]
    if {$physopt_uncertainty ne ""} {
        set_x3_setup_uncertainty $board_name $physopt_uncertainty "$step sweep"
    }

    set vcu118_vector_post_route [expr {
        $board_name eq "vcu118" &&
        $step eq "post_route_physopt" &&
        [vcu118_vector_enabled] eq "1"
    }]
    set sweep_order_env [getenv_default FROST_PHYSOPT_SWEEP_ORDER ""]
    if {$sweep_order_env ne ""} {
        set sweep_order [split_env_list $sweep_order_env]
    } elseif {$vcu118_vector_post_route} {
        set sweep_order [list AggressiveExplore]
    } else {
        set sweep_order [list \
        AggressiveExplore \
        Default \
        Explore \
        ExploreWithHoldFix \
        AlternateReplication \
        AggressiveFanoutOpt \
        AlternateFlowWithRetiming \
        RuntimeOptimized \
        ExploreWithAggressiveHoldFix \
        ]
    }

    # Retiming is the final ordinary pass. On X3's last routed stage, try
    # endpoint groups only after the ordinary passes stop making progress.
    # After the first route, VCU118 vector builds default to at most three
    # AggressiveExplore passes, repeating on a better worst path or a repair.
    set directive_sweep_order [list]
    foreach sweep_pass $sweep_order {
        if {$sweep_pass ne "-retime"} {
            lappend directive_sweep_order $sweep_pass
        }
    }
    set sweep_order $directive_sweep_order
    if {!($vcu118_vector_post_route && $sweep_order_env eq "")} {
        lappend sweep_order "-retime"
    }
    set endpoint_fallback 0
    if {$board_name eq "x3" && $step eq "post_second_route_physopt" &&
        $sweep_order_env eq "" && $physopt_uncertainty ne ""} {
        source [file join $script_directory x3_endpoint_physopt.tcl]
        lappend sweep_order EndpointAggressive EndpointTargeted EndpointClockEnable \
            EndpointClockIndividual EndpointPinRefine EndpointRouteRefine
        set endpoint_fallback 1
    }

    set total_physopt_passes [llength $sweep_order]
    set total_passes_run 0
    set sweep_num 1
    set early_exit 0
    set best_pass 0
    set best_sweep 0
    set best_directive ""
    set best_checkpoint [file join $work_directory phys_opt_best.dcp]
    file delete -force $best_checkpoint
    set routed [expr {$step ne "post_place_physopt"}]
    if {$routed} {
        source [file join $script_directory x3_endpoint_physopt.tcl]
    }
    set wns_tie_epsilon [getenv_default FROST_PHYSOPT_WNS_TIE_EPSILON 0.0005]
    set tns_keep_epsilon [getenv_default FROST_PHYSOPT_TNS_KEEP_EPSILON 0.0]
    set tns_repeat_epsilon [getenv_default FROST_PHYSOPT_TNS_REPEAT_EPSILON [getenv_default FROST_PHYSOPT_TNS_TIE_EPSILON 0.0]]
    set accepted_checkpoint_dir [getenv_default FROST_PHYSOPT_ACCEPTED_CHECKPOINT_DIR ""]
    if {$accepted_checkpoint_dir ne ""} {
        file mkdir $accepted_checkpoint_dir
    }

    set repeat_sweeps_value [getenv_default FROST_PHYSOPT_REPEAT_SWEEPS 1]
    if {$step eq "post_place_physopt"} {
        set repeat_sweeps_value [getenv_default FROST_POST_PLACE_PHYSOPT_REPEAT_SWEEPS $repeat_sweeps_value]
    } elseif {$step eq "post_route_physopt"} {
        set repeat_sweeps_value [getenv_default FROST_POST_ROUTE_PHYSOPT_REPEAT_SWEEPS $repeat_sweeps_value]
    } elseif {$step eq "post_second_route_physopt"} {
        set repeat_sweeps_value [getenv_default FROST_POST_SECOND_ROUTE_PHYSOPT_REPEAT_SWEEPS $repeat_sweeps_value]
    }
    set repeat_sweeps [expr {$repeat_sweeps_value ne "0"}]

    set max_sweeps_default [expr {$vcu118_vector_post_route ? 3 : 0}]
    set max_sweeps [getenv_default FROST_PHYSOPT_MAX_SWEEPS $max_sweeps_default]
    if {$step eq "post_place_physopt"} {
        set max_sweeps [getenv_default FROST_POST_PLACE_PHYSOPT_MAX_SWEEPS $max_sweeps]
    } elseif {$step eq "post_route_physopt"} {
        set max_sweeps [getenv_default FROST_POST_ROUTE_PHYSOPT_MAX_SWEEPS $max_sweeps]
    } elseif {$step eq "post_second_route_physopt"} {
        set max_sweeps [getenv_default FROST_POST_SECOND_ROUTE_PHYSOPT_MAX_SWEEPS $max_sweeps]
    }

    set initial_report [file join $work_directory phys_opt_initial_timing.rpt]
    report_timing_summary -file $initial_report
    set initial_timing_summary [get_setup_timing_summary $initial_report]
    set initial_report_wns [dict get $initial_timing_summary wns]
    set initial_tns [dict get $initial_timing_summary tns]

    set initial_worst_path [lindex [get_timing_paths -delay_type max -nworst 1 -max_paths 1] 0]
    set initial_wns ""
    if {$initial_worst_path ne ""} {
        set initial_wns [get_property SLACK $initial_worst_path]
    } elseif {$initial_report_wns ne ""} {
        set initial_wns $initial_report_wns
    }

    if {![regexp {^-?[0-9]+([.][0-9]+)?$} $initial_wns]} {error "Missing initial timing score"}
    set best_wns $initial_wns
    set best_tns $initial_tns
    set best_legal [expr {!$routed || [routed_candidate_legal $initial_report]}]
    set best_closed [expr {$best_legal && [setup_timing_met $initial_timing_summary $initial_wns]}]
    set best_directive "input_checkpoint"
    write_checkpoint -force $best_checkpoint
    puts "  Initial $step WNS/TNS: $best_wns ns / $best_tns ns"

    while {1} {
        set sweep_kept_improvement 0
        set try_endpoint_passes 0
        set sweep_start_wns $best_wns
        set sweep_start_tns $best_tns
        set sweep_start_legal $best_legal
        set pass_num 1
        puts ""
        puts "=========================================="
        if {$repeat_sweeps} {
            puts "  $step sweep iteration $sweep_num"
        } else {
            puts "  $step sweep"
        }
        puts "=========================================="

        foreach sweep_pass $sweep_order {
            set endpoint_pass [expr {$endpoint_fallback &&
                $sweep_pass in {EndpointAggressive EndpointTargeted EndpointClockEnable \
                    EndpointClockIndividual EndpointPinRefine EndpointRouteRefine}}]
            if {$endpoint_pass} {
                if {$sweep_pass eq "EndpointAggressive"} {
                    set try_endpoint_passes [expr {!$sweep_kept_improvement}]
                }
                if {!$try_endpoint_passes} {
                    incr pass_num
                    continue
                }
                set pass_label $sweep_pass
                set pass_display $sweep_pass
            } elseif {$sweep_pass eq "-retime"} {
                set pass_label "retime"
                set pass_display "-retime"
                set phys_opt_args [list -retime]
            } else {
                set pass_label $sweep_pass
                set pass_display $sweep_pass
                set phys_opt_args [list -directive $sweep_pass]
            }

            puts ""
            puts "------------------------------------------"
            if {$repeat_sweeps} {
                puts "  $step sweep $sweep_num, pass $pass_num/$total_physopt_passes: $pass_display"
            } else {
                puts "  $step pass $pass_num/$total_physopt_passes: $pass_display"
            }
            puts "------------------------------------------"
            if {$endpoint_pass} {
                if {[catch {
                    frost_x3_endpoint_physopt::run $sweep_pass $physopt_uncertainty $work_directory
                } endpoint_ran endpoint_error]} {
                    # A changed/removed endpoint may make exact cleanup fail.
                    # Discard the entire trial, including its temporary groups
                    # and margin, by reopening the saved best implementation.
                    puts "  Rejecting failed $pass_display: $endpoint_ran"
                    puts [dict get $endpoint_error -errorinfo]
                    if {![file exists $best_checkpoint]} {
                        error "Cannot restore a best checkpoint after failed $pass_display"
                    }
                    catch {close_design}
                    frost_open_checkpoint $best_checkpoint
                    incr total_passes_run
                    incr pass_num
                    continue
                }
                if {!$endpoint_ran} {
                    incr pass_num
                    continue
                }
            } else {
                phys_opt_design {*}$phys_opt_args
            }
            incr total_passes_run
            set pass_improved 0

            set pass_report [file join $work_directory [format "phys_opt_probe_s%02d_p%02d_%s_timing.rpt" $sweep_num $pass_num $pass_label]]
            report_timing_summary -file $pass_report
            set timing_summary [get_setup_timing_summary $pass_report]
            set report_wns [dict get $timing_summary wns]
            set tns [dict get $timing_summary tns]
            set candidate_valid [expr {!$routed || [routed_candidate_legal $pass_report]}]

            set worst_path [lindex [get_timing_paths -delay_type max -nworst 1 -max_paths 1] 0]
            set wns ""
            if {$worst_path ne ""} {
                set wns [get_property SLACK $worst_path]
            } elseif {$report_wns ne ""} {
                set wns $report_wns
            }

            if {![regexp {^-?[0-9]+([.][0-9]+)?$} $wns]} {error "Missing pass timing score"}
            if {$candidate_valid} {
                set setup_closed [setup_timing_met $timing_summary $wns]
                set newly_closed [expr {$setup_closed && !$best_closed}]
                set better_wns [expr {$wns > ($best_wns + $wns_tie_epsilon)}]
                set same_wns [expr {abs($wns - $best_wns) <= $wns_tie_epsilon}]
                set better_tns [expr {$tns ne "" && $tns > ($best_tns + $tns_keep_epsilon)}]
                puts ""
                if {$tns ne ""} {
                    puts "  WNS/TNS after $pass_display: $wns ns / $tns ns"
                } else {
                    puts "  WNS after $pass_display: $wns ns"
                }

                if {!$best_legal || $newly_closed ||
                    (($setup_closed || !$best_closed) && ($better_wns || ($same_wns && $better_tns)))} {
                    if {$newly_closed} {
                        set improvement_reason "setup closure"
                    } elseif {!$best_legal} {
                        set improvement_reason "restored legality"
                    } elseif {$better_wns} {
                        set improvement_reason "WNS"
                    } else {
                        set improvement_reason "TNS tie-break"
                    }
                    set best_wns $wns
                    set best_closed $setup_closed
                    set best_legal 1
                    if {$tns ne ""} {
                        set best_tns $tns
                    }
                    set best_pass $pass_num
                    set best_sweep $sweep_num
                    set best_directive $pass_display
                    write_checkpoint -force $best_checkpoint
                    if {$accepted_checkpoint_dir ne ""} {
                        set wns_name [string map [list - m . p] $wns]
                        set tns_name "na"
                        if {$tns ne ""} {
                            set tns_name [string map [list - m . p] $tns]
                        }
                        set accepted_base [format "%s_s%02d_p%02d_%s_wns_%s_tns_%s" $step $sweep_num $pass_num $pass_label $wns_name $tns_name]
                        set accepted_checkpoint [file join $accepted_checkpoint_dir "${accepted_base}.dcp"]
                        write_checkpoint -force $accepted_checkpoint
                        if {[file exists $pass_report]} {
                            file copy -force $pass_report [file join $accepted_checkpoint_dir "${accepted_base}_timing.rpt"]
                        }
                        puts "  Saved accepted $step checkpoint: $accepted_checkpoint"
                    }
                    set sweep_kept_improvement 1
                    set pass_improved 1
                    if {$tns ne ""} {
                        puts "  ** New best $step: WNS=$best_wns ns, TNS=$best_tns ns ($best_directive, sweep $best_sweep, pass $best_pass/$total_physopt_passes, $improvement_reason)"
                    } else {
                        puts "  ** New best $step: WNS=$best_wns ns ($best_directive, sweep $best_sweep, pass $best_pass/$total_physopt_passes, $improvement_reason)"
                    }
                }

                # Closure is retained even when rounded slack ties the old
                # failing checkpoint; only then can the sweep stop early.
                if {$setup_closed} {
                    set scope [expr {$routed ? "routed design" : "placement setup only"}]
                    puts "  ** Timing met; stopping $step sweep early after $total_passes_run total phys_opt passes ($scope)"
                    set early_exit 1
                    break
                }
            }

            if {($repeat_sweeps || $endpoint_pass) && !$pass_improved && [file exists $best_checkpoint]} {
                puts ""
                puts "  Reverting non-improving $step pass; restoring best WNS=$best_wns ns, TNS=$best_tns ns"
                close_design
                frost_open_checkpoint $best_checkpoint
            }

            incr pass_num
        }

        set continue_sweeps 0
        if {$early_exit} {
            set continue_sweeps 0
        } elseif {!$repeat_sweeps} {
            set continue_sweeps 0
        } elseif {!$sweep_kept_improvement} {
            puts ""
            puts "  No WNS/TNS improvement during $step sweep iteration $sweep_num; stopping after convergence"
            set continue_sweeps 0
        } else {
            set sweep_wns_delta [expr {$best_wns - $sweep_start_wns}]
            set sweep_tns_delta ""
            if {$best_tns ne "" && $sweep_start_tns ne ""} {
                set sweep_tns_delta [expr {$best_tns - $sweep_start_tns}]
            }
            set repeat_for_wns [expr {$best_wns > ($sweep_start_wns + $wns_tie_epsilon)}]
            set repeat_for_tns 0
            if {!$vcu118_vector_post_route && $sweep_tns_delta ne "" && abs($best_wns - $sweep_start_wns) <= $wns_tie_epsilon} {
                set repeat_for_tns [expr {$sweep_tns_delta > $tns_repeat_epsilon}]
            }
            # Repairing a routing, hold, pulse-width or skew violation can
            # cost setup margin. Give the legal checkpoint a recovery sweep.
            set repeat_for_legal [expr {!$sweep_start_legal && $best_legal}]
            if {!$repeat_for_legal && !$repeat_for_wns && !$repeat_for_tns} {
                puts ""
                if {$sweep_tns_delta ne ""} {
                    puts "  Kept best $step improvement from sweep $sweep_num, but sweep delta WNS=[format %.3f $sweep_wns_delta] ns, TNS=[format %.3f $sweep_tns_delta] ns is below repeat threshold; stopping repeated sweeps"
                } else {
                    puts "  Kept best $step improvement from sweep $sweep_num, but sweep WNS delta=[format %.3f $sweep_wns_delta] ns is below repeat threshold; stopping repeated sweeps"
                }
                set continue_sweeps 0
            } elseif {$max_sweeps ne "0" && $sweep_num >= $max_sweeps} {
                puts ""
                puts "  Reached max repeated $step sweeps ($max_sweeps); stopping"
                set continue_sweeps 0
            } else {
                puts ""
                if {$sweep_tns_delta ne ""} {
                    puts "  $step sweep iteration $sweep_num improved enough to repeat (WNS delta=[format %.3f $sweep_wns_delta] ns, TNS delta=[format %.3f $sweep_tns_delta] ns); starting another sweep from best checkpoint"
                } else {
                    puts "  $step sweep iteration $sweep_num improved enough to repeat (WNS delta=[format %.3f $sweep_wns_delta] ns); starting another sweep from best checkpoint"
                }
                set continue_sweeps 1
            }
        }

        if {![file exists $best_checkpoint]} {error "Missing best checkpoint"}
        puts ""
        if {$best_pass == 0} {
            puts "  Restoring best $step checkpoint: input checkpoint (WNS=$best_wns ns, TNS=$best_tns ns)"
        } else {
            puts "  Restoring best $step pass: $best_directive (sweep $best_sweep, pass $best_pass/$total_physopt_passes, WNS=$best_wns ns, TNS=$best_tns ns)"
        }
        close_design
        frost_open_checkpoint $best_checkpoint

        write_physopt_iteration_outputs $work_directory $step $board_name $physopt_uncertainty $continue_sweeps $sweep_num

        if {!$continue_sweeps} {
            break
        }

        incr sweep_num
    }

    if {$early_exit} {
        puts "** DONE — $step sweep complete ($total_passes_run total phys_opt passes, stopped early on closure)"
    } else {
        puts "** DONE — $step sweep complete ($total_passes_run total phys_opt passes)"
    }

} elseif {$step eq "route"} {
    # Routing
    if {$checkpoint_path eq ""} {
        puts "Error: route step requires checkpoint_path"
        exit 1
    }
    open_timing_checkpoint $checkpoint_path $work_directory

    # Route X3 at zero added setup uncertainty, whatever the input carries.
    if {$board_name eq "x3"} {
        set_clock_uncertainty -from clock_from_mmcm -to clock_from_mmcm 0.0 -setup
    }
    route_design -directive $directive -tns_cleanup

    write_checkpoint -force $work_directory/post_route.dcp
    report_timing_summary -file $work_directory/post_route_timing.rpt
    report_utilization -file $work_directory/post_route_util.rpt
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $work_directory/post_route_high_fanout.rpt
    write_failing_paths_csv $work_directory/post_route_failing_paths.csv $work_directory/post_route_timing.rpt
    source [file join $script_directory x3_endpoint_physopt.tcl]
    if {![routed_candidate_legal $work_directory/post_route_timing.rpt 1]} {
        error "Incomplete routing or bus-skew violation"
    }

    puts "** DONE — route_design complete with directive: $directive"

} elseif {$step eq "second_route"} {
    # Second route without -tns_cleanup, starting from post-route phys-opt. X3's
    # overconstraint was already cleared in the first route checkpoint.
    if {$checkpoint_path eq ""} {
        puts "Error: second_route step requires checkpoint_path"
        exit 1
    }
    open_timing_checkpoint $checkpoint_path $work_directory

    route_design -directive $directive

    write_checkpoint -force $work_directory/post_second_route.dcp
    report_timing_summary -file $work_directory/post_second_route_timing.rpt
    report_utilization -file $work_directory/post_second_route_util.rpt
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $work_directory/post_second_route_high_fanout.rpt
    write_failing_paths_csv $work_directory/post_second_route_failing_paths.csv $work_directory/post_second_route_timing.rpt
    source [file join $script_directory x3_endpoint_physopt.tcl]
    if {![routed_candidate_legal $work_directory/post_second_route_timing.rpt 1]} {
        error "Incomplete routing or bus-skew violation"
    }

    puts "** DONE — second route_design complete with directive: $directive"

} elseif {$step eq "bitstream"} {
    # Bitstream generation
    if {$checkpoint_path eq ""} {
        puts "Error: bitstream step requires checkpoint_path"
        exit 1
    }
    frost_open_checkpoint $checkpoint_path
    source [file join $script_directory x3_local_placement.tcl]
    frost_x3_local_placement::recover_unfixed_ports $checkpoint_path

    # Final reports
    if {$board_name in {x3 vcu118}} {
        frost_ddr::check $board_name final
        frost_nic::check $board_name final
    }
    report_timing_summary -file $work_directory/final_timing.rpt
    report_utilization -file $work_directory/final_util.rpt
    report_high_fanout_nets -timing -load_types -max_nets 50 -file $work_directory/final_high_fanout.rpt
    report_drc -file $work_directory/final_drc.rpt
    report_bus_skew -max_paths 1 -nworst 1 -file $work_directory/final_bus_skew.rpt
    write_failing_paths_csv $work_directory/final_failing_paths.csv $work_directory/final_timing.rpt
    source [file join $script_directory x3_endpoint_physopt.tcl]
    report_route_status -file $work_directory/final_route_status.rpt
    set summary [get_setup_timing_summary $work_directory/final_timing.rpt]
    if {![setup_timing_met $summary] || ![frost_x3_endpoint_physopt::candidate_is_legal \
            $work_directory/final_timing.rpt $work_directory/final_route_status.rpt $work_directory/final_bus_skew.rpt]} {
        error "Final setup, hold, pulse width, routing or bus skew failed"
    }
    check_final_coverage $board_name $work_directory/final_timing.rpt $work_directory/final_bus_skew.rpt

    set bitstream_name ${board_name}_frost.bit
    set image_status plain
    if {[getenv_default FROST_DEBUG_ILA 0] eq "1" &&
        [llength [get_debug_cores -quiet u_ila_fetch]] != 1} {
        error "Expected the fetch debug core in the final checkpoint"
    }
    if {[llength [get_debug_cores -quiet]] > 0} {
        set image_status probes
        # The Hardware Manager needs the probes file to see the ILA.
        write_debug_probes -force $work_directory/${board_name}_frost.ltx
        puts "** Debug probes: $work_directory/${board_name}_frost.ltx"
    }

    write_bitstream -force $work_directory/$bitstream_name
    set status_file [open $work_directory/image_status.txt w]
    puts $status_file $image_status
    close $status_file
    puts "** DONE — bitstream generated: $work_directory/$bitstream_name"

} else {
    puts "Error: Unknown step '$step'"
    puts "Valid steps: synth, opt, place, quick_route, post_place_physopt, route, post_route_physopt, second_route, post_second_route_physopt, bitstream"
    exit 1
}

exit
