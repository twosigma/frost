#    Copyright (c) 2026 John Goodacre.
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
#
# Floorplan of the RVY design with the vector unit on the AMD/Xilinx VCU118,
# applied after vcu118_vector.xdc when FROST_RVY=1 and FROST_VECTOR=1. The
# capability logic fills the part of SLR2 that the vector unit left free, so
# the SoC peripherals may go to any SLR, but for the 10G MAC, which stays beside
# its transceiver in SLR2. The rest stays in pblock_slr2.

# Opt and place restore these regions from the prior checkpoint.
expr {[get_pblocks -quiet pblock_soc_any] eq "" ? [create_pblock pblock_soc_any] : ""}
resize_pblock pblock_soc_any -add {SLR0 SLR1 SLR2}

# pblock_slr2 may hold the SoC by name or through its parent. Remove what it
# holds by name; the region over all SLRs overrides the parent's.
set soc_in_slr2 [get_cells -quiet -of_objects [get_pblocks pblock_slr2] -filter {
    NAME =~ "*/cpu_and_memory_subsystem/soc" || NAME =~ "*/cpu_and_memory_subsystem/soc/*"
}]
expr {[llength $soc_in_slr2] ? [remove_cells_from_pblock [get_pblocks pblock_slr2] $soc_in_slr2] : ""}
add_cells_to_pblock [get_pblocks pblock_soc_any] [get_cells -quiet -hierarchical -filter {
    NAME =~ "u_frost_subsystem/*/cpu_and_memory_subsystem/soc" && !IS_PRIMITIVE
}]

# The 10G MAC runs on the transceiver's clocks. Free to use every SLR, it was
# split across the SLR1/SLR2 boundary, with paths that crossed it four times.
expr {[get_pblocks -quiet pblock_nic_mac] eq "" ? [create_pblock pblock_nic_mac] : ""}
resize_pblock pblock_nic_mac -add {SLR2}
set mac_in_soc_any [get_cells -quiet -of_objects [get_pblocks pblock_soc_any] -filter {
    NAME =~ "*gen_nic_mac_10g.nic_mac" || NAME =~ "*gen_nic_mac_10g.nic_mac/*"
}]
expr {[llength $mac_in_soc_any] ? [remove_cells_from_pblock [get_pblocks pblock_soc_any] $mac_in_soc_any] : ""}
add_cells_to_pblock [get_pblocks pblock_nic_mac] [get_cells -quiet -hierarchical -filter {
    NAME =~ "u_frost_subsystem/*/cpu_and_memory_subsystem/soc/*gen_nic_mac_10g.nic_mac" && !IS_PRIMITIVE
}]
