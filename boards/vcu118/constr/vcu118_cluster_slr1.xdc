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
#
# Optional cluster-memory floorplan for AMD/Xilinx VCU118. The opt and place
# steps apply it after vcu118.xdc and vcu118_vector.xdc when
# FROST_SPLIT_CLUSTER_SLR1=1. The cluster memory (coherent home, L2, arbiters,
# prefetcher and DMA ingress) goes to SLR1. The hart, the memory fabric, the
# SoC and the DDR controller stay in SLR2. The links between the two sides need
# MEMORY_LINK_STAGES of 2 or more, so that each crossing starts and ends in a
# register.

# Hard regions: the placer may move cells out of a soft region, and a stage
# register on the wrong side leaves a LUT driving the crossing.
expr {[get_pblocks -quiet pblock_cluster_slr1] eq "" ? [create_pblock pblock_cluster_slr1] : ""}
resize_pblock pblock_cluster_slr1 -add {SLR1}
set_property IS_SOFT FALSE [get_pblocks pblock_cluster_slr1]
expr {[get_pblocks -quiet pblock_links_slr2] eq "" ? [create_pblock pblock_links_slr2] : ""}
resize_pblock pblock_links_slr2 -add {SLR2}
set_property IS_SOFT FALSE [get_pblocks pblock_links_slr2]

set cluster_cells [get_cells -quiet -hierarchical -filter {
    NAME =~ "u_frost_subsystem/*/cluster_memory" && !IS_PRIMITIVE
}]
remove_cells_from_pblock [get_pblocks pblock_slr2] $cluster_cells
add_cells_to_pblock [get_pblocks pblock_cluster_slr1] $cluster_cells

# The memory fabric serves the hart's uncached ports, which have no stages. It
# stays beside the hart with its reset leaf (RstLeafFabric).
set fabric_cells [get_cells -quiet -hierarchical -filter {
    NAME =~ "u_frost_subsystem/*/cluster_memory/memory_fabric" && !IS_PRIMITIVE
}]
remove_cells_from_pblock [get_pblocks pblock_cluster_slr1] $fabric_cells
add_cells_to_pblock [get_pblocks pblock_slr2] $fabric_cells
set fabric_reset [get_cells -quiet -hierarchical -regexp {^u_frost_subsystem/.*/cluster_memory/[^/]*rst_leaf_q_reg\[8\].*$}]
remove_cells_from_pblock [get_pblocks pblock_cluster_slr1] $fabric_reset
add_cells_to_pblock [get_pblocks pblock_slr2] $fabric_reset

# A link straddles the boundary, so no region holds a whole link. Its registers
# and the LUTs that drive them are assigned below. Its other LUTs stay free.
remove_cells_from_pblock [get_pblocks pblock_slr2] [get_cells -quiet -hierarchical -regexp {^u_frost_subsystem/.*/cpu/link_[a-z_]+$}]
remove_cells_from_pblock [get_pblocks pblock_cluster_slr1] [get_cells -quiet -hierarchical -regexp {^u_frost_subsystem/.*/cluster_memory/link_[a-z_]+$}]

# Links into SLR1 run from the hart and SoC to the cluster memory, and carry the
# fabric's responses to the home. Links into SLR2 run the other way.
set into_slr1 {^u_frost_subsystem/.*/link_(d|c|r|w|line_d|line_c|fatal_in|dma_req|down_resp)/.*}
set into_slr2 {^u_frost_subsystem/.*/link_(p|g|u|wa|line_g|line_u|fatal_out|events|dma_resp|down_req)/.*}

# The sending side holds the first forward register, the credits and every
# return register after the first. The receiving side holds the rest.
set sending {((valid|seq_stage)_q_reg\[0\]|return_q_reg\[[1-9]\]|(credits?|reset|seq)_q_reg).*}
set receiving {((valid|seq_stage)_q_reg\[[1-9]\]|return_q_reg\[0\]|(buffer|head|tail|count|consumed)_q_reg).*}
set control_slr1 [get_cells -quiet -hierarchical -regexp "$into_slr2$sending|$into_slr1$receiving"]
set control_slr2 [get_cells -quiet -hierarchical -regexp "$into_slr1$sending|$into_slr2$receiving"]
add_cells_to_pblock [get_pblocks pblock_cluster_slr1] $control_slr1
add_cells_to_pblock [get_pblocks pblock_links_slr2] $control_slr2

# One reset leaf serves both sides of a link, and synthesis can add the reset in
# a LUT. The LUTs that drive a control register stay on that register's side.
set logic_slr1 [get_cells -quiet -filter {REF_NAME =~ LUT*} -of_objects [get_pins -quiet -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -quiet -filter {TYPE != POWER && TYPE != GROUND && TYPE != GLOBAL_CLOCK} -of_objects [get_pins -quiet -filter {DIRECTION == IN} -of_objects $control_slr1]]]]
set logic_slr2 [get_cells -quiet -filter {REF_NAME =~ LUT*} -of_objects [get_pins -quiet -leaf -filter {DIRECTION == OUT} -of_objects [get_nets -quiet -filter {TYPE != POWER && TYPE != GROUND && TYPE != GLOBAL_CLOCK} -of_objects [get_pins -quiet -filter {DIRECTION == IN} -of_objects $control_slr2]]]]
add_cells_to_pblock [get_pblocks pblock_cluster_slr1] $logic_slr1
add_cells_to_pblock [get_pblocks pblock_links_slr2] $logic_slr2

# One vector holds the payload of every stage, so its index does not name the
# stage. A payload register loaded from another one belongs to a later stage.
# Opt and place both read this file, so each register leaves the region of the
# earlier pass before it joins one.
set payload {payload_q_reg.*}
set sent_to_slr1 [get_cells -quiet -hierarchical -regexp "$into_slr1$payload"]
set held_in_slr1 [get_cells -quiet -filter {NAME =~ "*payload_q_reg*"} -of_objects [get_pins -quiet -leaf -filter {REF_PIN_NAME == D} -of_objects [get_nets -quiet -of_objects [get_pins -quiet -filter {REF_PIN_NAME == Q} -of_objects $sent_to_slr1]]]]
remove_cells_from_pblock [get_pblocks pblock_cluster_slr1] $sent_to_slr1
add_cells_to_pblock [get_pblocks pblock_links_slr2] $sent_to_slr1
remove_cells_from_pblock [get_pblocks pblock_links_slr2] $held_in_slr1
add_cells_to_pblock [get_pblocks pblock_cluster_slr1] $held_in_slr1
set sent_to_slr2 [get_cells -quiet -hierarchical -regexp "$into_slr2$payload"]
set held_in_slr2 [get_cells -quiet -filter {NAME =~ "*payload_q_reg*"} -of_objects [get_pins -quiet -leaf -filter {REF_PIN_NAME == D} -of_objects [get_nets -quiet -of_objects [get_pins -quiet -filter {REF_PIN_NAME == Q} -of_objects $sent_to_slr2]]]]
remove_cells_from_pblock [get_pblocks pblock_links_slr2] $sent_to_slr2
add_cells_to_pblock [get_pblocks pblock_cluster_slr1] $sent_to_slr2
remove_cells_from_pblock [get_pblocks pblock_cluster_slr1] $held_in_slr2
add_cells_to_pblock [get_pblocks pblock_links_slr2] $held_in_slr2
