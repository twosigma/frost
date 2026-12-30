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

# Only the RVY design inserts a module between the JTAG master and S01.
# The two address spaces use the same region-relative byte addresses.
set ::ddr_guard_file [file normalize [file join [file dirname [info script]] \
    .. .. boards xilinx_ddr_guard.v]]

proc connect_ddr_guard {bits} {
  add_files -norecurse $::ddr_guard_file
  set guard [create_bd_cell -type module -reference xilinx_ddr_guard ddr_guard]
  set_property CONFIG.DDR_BITS $bits $guard
  create_bd_port -dir I load_enable
  create_bd_port -dir O load_busy
  foreach pin {jtag_clk jtag_aresetn load_enable load_busy} {
    connect_bd_net [get_bd_ports $pin] [get_bd_pins ddr_guard/$pin]
  }
  connect_bd_intf_net [get_bd_intf_pins jtag_axi_ddr/M_AXI] [get_bd_intf_pins ddr_guard/S_AXI]
  connect_bd_intf_net [get_bd_intf_pins ddr_guard/M_AXI] [get_bd_intf_pins ddr_smc/S01_AXI]

  # Decode every 32-bit address at the guard, including refused requests.
  set segment [get_bd_addr_segs -of_objects [get_bd_intf_pins ddr_guard/S_AXI]]
  set space [get_bd_addr_spaces -of_objects [get_bd_intf_pins ddr_guard/M_AXI]]
  if {[llength $segment] != 1 || [llength $space] != 1} {
    error "Expected one DDR guard register segment and one master address space"
  }
  assign_bd_address -offset 0 -range 0x100000000 \
      -target_address_space [get_bd_addr_spaces jtag_axi_ddr/Data] $segment -force
  set capacity [expr {1 << $bits}]
  assign_bd_address -offset 0 -range $capacity -target_address_space $space \
      [get_bd_addr_segs ddr4_0/C0_DDR4_MEMORY_MAP/C0_DDR4_ADDRESS_BLOCK] -force
  assign_bd_address -offset $capacity -range 0x00008000 -target_address_space $space \
      [get_bd_addr_segs ddr4_0/C0_DDR4_MEMORY_MAP_CTRL/C0_REG] -force
}
