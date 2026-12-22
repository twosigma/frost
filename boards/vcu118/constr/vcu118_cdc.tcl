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

# Sourced after synth_design, when the PCS/PMA IP has been linked, and after
# nic_recovery.tcl, whose frost_nic procedures check the matched pins.
# The post-synthesis checkpoint carries these constraints to later steps.
proc vcu118_check_pcs_ready {} {
  set pcs [get_clocks -of_objects [get_pins {u_eth1g/u_loop_125_sync/stage_q_reg[0][0]/C}]]
  set div4 [get_clocks -of_objects [get_pins u_clock_gen/u_mmcm/CLKOUT1]]
  frost_nic::require "PCS clock" $pcs 1
  frost_nic::require "CPU/4 clock" $div4 1

  # The PCS launches its reset on the 125 MHz clock. The PLL LOCKED outputs
  # have no launch clock, so only the reset has a path to bound.
  set reset [get_pins {u_eth1g/u_pcs_ready_sync/stage_q_reg[0][2]/D}]
  set locks [get_pins {u_eth1g/u_pcs_ready_sync/stage_q_reg[0][1]/D
                       u_eth1g/u_pcs_ready_sync/stage_q_reg[0][0]/D}]
  frost_nic::require "PCS reset first stage" $reset 1
  frost_nic::require "PLL lock first stages" $locks 2
  set_max_delay -datapath_only 3.0 -from $pcs -to $reset
  set_false_path -to $locks
  frost_nic::paths $reset $pcs 0

  # CPU/4 and the CPU clock share an MMCM. The clock-ready level and the
  # diagnostic toggle leave CPU/4 flops, so keep the hold check on each NIC
  # sample for the router to meet. No PCS launch may reach them.
  set samples [get_pins -hierarchical -filter {
      NAME =~ "*nic_1g_mac/u_cdc/u_clk_ok_sync/stage_q_reg[0][*]/D" ||
      NAME =~ "*nic_1g/u_phy_status_sync/stage_q_reg[0][1]/D" ||
      NAME =~ "*nic_1g/u_csr/g_phy_diag.u_diag_tog_sync/stage_q_reg[0][0]/D"}]
  frost_nic::require "NIC samples of CPU/4 levels" $samples 4
  frost_nic::paths $samples $div4 0 min 0.0
  set mixed [get_timing_paths -quiet -from $pcs -to $samples]
  if {[llength $mixed]} {
    error "VCU118 CDC found a PCS launch into [get_property ENDPOINT_PIN [lindex $mixed 0]]"
  }
}

vcu118_check_pcs_ready
