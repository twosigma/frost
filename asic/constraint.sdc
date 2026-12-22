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

# Timing constraints for platform_top in the OpenROAD flow (asic/config.mk).
#
# The core clock is the X3 target, 322.265625 MHz (CLK_FREQ_HZ in
# platform_top.sv), unless the environment variable FROST_CORE_CLOCK_PERIOD
# gives another period in ns; asic/README.md describes finding the fmax with
# it. ORFS reads the default for ABC from the first clk_period assignment, so
# that assignment keeps a plain number. The program-loading port runs on the
# core clock divided by four. The NIC's MAC clocks are the X3 GTY's TX and RX
# user clocks, the 161.1328125 MHz Ethernet reference rate
# (boards/x3/constr/x3.xdc). The JTAG clock serves the TAP that platform_top
# instantiates with its default DEBUG_JTAG_TAP=1; 10 MHz is ten times the
# OpenOCD adapter speed in fpga/debug.
set clk_period 3.103
# OpenSTA keeps times in single precision and writes the constraints for later
# stages with four decimals. Below 100 ns with at most four decimals, both
# core clock periods survive that exactly, and the div4 period stays four
# core periods.
if { [info exists ::env(FROST_CORE_CLOCK_PERIOD)] && $::env(FROST_CORE_CLOCK_PERIOD) ne "" } {
  set clk_period $::env(FROST_CORE_CLOCK_PERIOD)
  if { ![regexp {^(0|[1-9][0-9]?)(\.[0-9]{1,4})?$} $clk_period] || $clk_period == 0 } {
    error "FROST_CORE_CLOCK_PERIOD must be a positive number of ns below 100 with\
      at most four decimals, not '$clk_period'"
  }
}
create_clock -name core_clk -period $clk_period [get_ports i_clk]
create_clock -name core_clk_div4 -period [expr { 4 * $clk_period }] [get_ports i_clk_div4]
set mac_period 6.206
create_clock -name nic_tx_clk -period $mac_period [get_ports i_nic_tx_clk]
create_clock -name nic_rx_clk -period $mac_period [get_ports i_nic_rx_clk]
create_clock -name jtag_tck -period 100.0 [get_ports i_jtag_tck]

# A dual-clock FIFO write completes at Tw/2. The first useful read can
# reach the array at 2.5 Tr. Check both directions, even in split CPU mode.
if {5 * $clk_period <= $mac_period || $clk_period >= 5 * $mac_period} {
  puts "Warning: timing experiment only. NIC SRAM FIFOs require Tmac/5 < Tsoc < 5*Tmac before margin."
}

set cpu_boundary 0
if {[info exists ::env(FROST_CPU_CLOCK_PERIOD)] && $::env(FROST_CPU_CLOCK_PERIOD) ne ""} {
  set cpu_boundary 1
  set cpu_period $::env(FROST_CPU_CLOCK_PERIOD)
  if {![regexp {^(0|[1-9][0-9]?)(\.[0-9]{1,4})?$} $cpu_period] || $cpu_period == 0} {
    error "FROST_CPU_CLOCK_PERIOD must be positive ns below 100 with at most four decimals"
  }
  create_clock -name cpu_clk -period $cpu_period [get_ports i_cpu_clk]
}

# Board-level I/O takes a fifth of the period on each side of a port, timed
# against the clock as it arrives inside the chip, as if a PLL aligned the
# board's clock with a point inside it, or the logic beyond the ports shared
# the clock tree. Each clock has an I/O copy, generated at the clock pin of
# one register at its interface, and the port delays count from the copy:
# after clock tree synthesis its edges arrive with the tree's delay to that
# pin, and before it, while the clocks are ideal, with the master's edges.
# Find a register through an interface port's combinational cone, then take
# its clock pin in the requested domain. Synthesis can merge registers and
# retain either name (the TAP's BYPASS bit and IDCODE bit 31 are identical),
# so neither register names nor library pin names belong in this lookup.
# When several pins qualify, sort their full names to choose reproducibly;
# every candidate is at the interface and carries the requested clock.
# set_input_delay -reference_pin
# would say the same, but OpenROAD in the ORFS image crashes on any input
# delay that uses it. Clock tree synthesis would take a copy for a second
# clock on its master's net, so it takes the clock ports' nets as its roots
# from CTS_ARGS in config.mk, which lists each clock's port.
proc io_reference_pin {clock port_name} {
  set port [get_ports -quiet $port_name]
  if {[llength $port] != 1} {
    error "constraint.sdc: the I/O reference port for $clock, $port_name, must exist exactly once"
  }
  if {[get_property $port direction] eq "input"} {
    set endpoints [get_fanout -from $port -flat -endpoints_only]
  } else {
    set endpoints [get_fanin -to $port -flat -startpoints_only]
  }
  set candidates {}
  if {[llength $endpoints]} {
    set cells [get_cells -quiet -of_objects $endpoints]
    if {[llength $cells]} {
      foreach pin [get_pins -of_objects $cells -filter {is_register_clock == true}] {
        if {[get_clocks $clock] in [get_property $pin clocks]} {
          lappend candidates [list [get_full_name $pin] $pin]
        }
      }
    }
  }
  if {![llength $candidates]} {
    error "constraint.sdc: no $clock register clock pin at I/O reference port $port_name"
  }
  set pin [lindex [lsort -index 0 $candidates] 0 1]
  puts "constraint.sdc: $clock I/O reference at $port_name: [get_full_name $pin]"
  return $pin
}
set io_references {
  core_clk i_clk o_ddr_axi_arvalid
  core_clk_div4 i_clk_div4 {i_instr_mem_wrdata[0]}
  nic_tx_clk i_nic_tx_clk {o_nic_tx_raw_data[0]}
  nic_rx_clk i_nic_rx_clk {i_nic_rx_raw_data[0]}
  jtag_tck i_jtag_tck i_jtag_tdi
}
if {$cpu_boundary} {
  lset io_references 2 o_uart_rx_ready
}
foreach {clock source port} $io_references {
  set pin [io_reference_pin $clock $port]
  create_generated_clock -name ${clock}_io -source [get_ports $source] -divide_by 1 $pin
}

# The quarter-rate clock is derived from the core clock, as on the X3, so the
# two are related: both rise at time 0, and paths between them are timed. The
# crossings between them rely on that, such as dc_fifo's binary pointers in
# the debug slice writer. Leave this pair under ordinary setup/hold checks.
# Asynchronous groups would mask the crossing limits below.

# Ports take the core clock unless listed here.
set io_fraction 0.2
set port_clocks {
  i_instr_mem_* core_clk_div4
  i_nic_rx_raw_* nic_rx_clk
  i_nic_rx_signal_ok nic_rx_clk
  o_nic_tx_raw_* nic_tx_clk
  i_jtag_tms jtag_tck
  i_jtag_tdi jtag_tck
  i_jtag_trst_n jtag_tck
  o_jtag_tdo jtag_tck
}
# Asynchronous levels, synchronized inside the design.
set async_ports {i_power_on_rst i_nic_tx_clk_ok i_nic_rx_clk_ok i_nic_phy_status*}

proc port_clock { port_name } {
  foreach {pattern clock} $::port_clocks {
    if { [string match $pattern $port_name] } {
      return $clock
    }
  }
  return core_clk
}

foreach port [all_inputs -no_clocks] {
  set clock [port_clock [get_full_name $port]]
  set period [get_property [get_clocks $clock] period]
  if {[get_full_name $port] eq "i_jtag_trst_n"} {
    # TRST_N directly resets both rising- and falling-edge TAP registers.
    # Release 10-20 ns after TCK falls, keeping TCK low until the next rise.
    # Keep recovery and removal checks at both edges.
    set_input_delay 10 -clock jtag_tck_io -clock_fall -min $port
    set_input_delay 20 -clock jtag_tck_io -clock_fall -max -add_delay $port
  } else {
    set_input_delay [expr { $period * $io_fraction }] -clock ${clock}_io $port
  }
}
foreach port [all_outputs] {
  set clock [port_clock [get_full_name $port]]
  set period [get_property [get_clocks $clock] period]
  set_output_delay [expr { $period * $io_fraction }] -clock ${clock}_io $port
}
set_false_path -from [get_ports $async_ports]

# Bound both directions between asynchronous domains, including registers
# clocked by an I/O copy. Zero minimum and a maximum below the shorter
# period bound inter-bit spread without assuming a clock phase. Keep the
# first synchronizer inputs in scope. Later stages use their local clocks.
proc bound_crossing {a b} {
  set limit [expr {0.8 * min([get_property [get_clocks [lindex $a 0]] period],
                           [get_property [get_clocks [lindex $b 0]] period])}]
  foreach {src dst} [list $a $b $b $a] {
    set_max_delay $limit -ignore_clock_latency -from [get_clocks $src] -to [get_clocks $dst]
    set_min_delay 0 -ignore_clock_latency -from [get_clocks $src] -to [get_clocks $dst]
  }
}
set soc_clocks {core_clk core_clk_io}
set tx_clocks {nic_tx_clk nic_tx_clk_io}
set rx_clocks {nic_rx_clk nic_rx_clk_io}
# FIFO Gray pointers, event counts, held configuration and checksum data.
# Includes the core clock probes, phase/grant commands, applied replies,
# TX trip and its core receipt. All bounds are bidirectional.
bound_crossing $soc_clocks $tx_clocks
bound_crossing $soc_clocks $rx_clocks
# RX-to-TX pause mailbox, MAC/PCS startup_reply and fault_sync,
# plus the return acknowledgement, startup_request and TX probe of RX.
bound_crossing $rx_clocks $tx_clocks

set cpu_clocks $soc_clocks
if {$cpu_boundary} {
  set cpu_clocks cpu_clk
  bound_crossing $cpu_clocks $soc_clocks
}
# The DTM sends held DMI requests and responses beside synchronized toggles.
bound_crossing {jtag_tck jtag_tck_io} $cpu_clocks

# Only the asynchronous controls of the release chains are exempt.
# Count pins per chain so even a partial match fails at synthesis. Use the
# RTL scopes, independent of generated register names and library pins.
# The MAC uses two stages. Each power-on preset uses two stages, and each
# CPU reset pair uses five stages followed by two-stage per-domain samplers.
# Keep paths to the CPU leaves timed.
set reset_chains {}
set mac_cdc soc.gen_cached_tier.gen_nic_mac_10g.nic_mac.u_cdc
foreach domain {u_tx_reset u_rx_reset} {
  foreach chain {sync_core sync_req} {
    lappend reset_chains $mac_cdc.$domain.$chain 2
  }
}
lappend reset_chains soc.gen_soc_power_on.preset 2
if {$cpu_boundary} {
  lappend reset_chains soc.gen_cpu_power_on.preset 2
  foreach pair {fabric_reset debug_reset sysreset_reset ndmreset_reset} {
    foreach chain {reset_a reset_b peer_a peer_b} {
      lappend reset_chains soc.gen_clock_resets.$pair.$chain 5
    }
  }
}
set async_pins [all_registers -async_pins]
foreach {scope stages} $reset_chains {
  set reset_pins {}
  foreach pin $async_pins {
    if {[string match "$scope.*" [get_full_name $pin]]} {
      lappend reset_pins $pin
    }
  }
  if {[llength $reset_pins] != $stages} {
    error "constraint.sdc: expected $stages asynchronous reset pins in $scope, found [llength $reset_pins]"
  }
  set_false_path -to $reset_pins
}
