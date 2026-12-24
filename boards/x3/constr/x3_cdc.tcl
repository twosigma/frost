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

# Sourced after synth_design, when the GTY and DDR IP have been linked.
# Check the actual matches independently of the early XDC queries.
proc x3_require_count {name objects expected} {
  if {[llength $objects] != $expected} {
    error "X3 CDC expected $expected $name, found [llength $objects]"
  }
}

# Require $count pins, each ending one timed path from $from bound to $bound ns.
proc x3_require_bound {name pins count from bound} {
  x3_require_count $name $pins $count
  set paths [get_timing_paths -from $from -to $pins -max_paths $count -nworst 1]
  x3_require_count "timed $name" $paths $count
  foreach path $paths {
    if {[get_property REQUIREMENT $path] != $bound ||
        ![string is double -strict [get_property SLACK $path]]} {
      error "X3 CDC missing $bound ns bound on [get_property ENDPOINT_PIN $path]"
    }
  }
  return $bound
}

proc x3_check_nic {cpu_clk_div} {
  set channel [get_cells -hierarchical -filter {REF_NAME == GTYE4_CHANNEL && NAME =~ nic_transceiver/*}]
  x3_require_count "NIC GTY channel" $channel 1
  set clocks [get_clocks -of_objects [get_nets main_clock]]
  x3_require_count "main clock" $clocks 1
  if {[get_property NAME $clocks] ne "clock_from_mmcm"} {
    error "X3 CDC missing clock_from_mmcm on main_clock"
  }
  foreach pin [list [get_pins -of_objects $channel -filter {REF_PIN_NAME == TXUSRCLK2}] \
                    [get_pins -of_objects $channel -filter {REF_PIN_NAME == RXUSRCLK2}] \
                    [get_pins freerun_clock_buffer/O]] {
    set ck [get_clocks -of_objects $pin]
    x3_require_count "clock on $pin" $ck 1
    lappend clocks $ck
  }
  x3_require_count "distinct NIC clocks" [lsort -unique $clocks] 4
  foreach ck $clocks {
    if {[get_property PERIOD $ck] <= 3.0} {error "X3 CDC requires $ck period > 3 ns"}
  }

  set stages [get_pins -hierarchical -filter {NAME =~ "*/stage_q_reg[0][*]/D" &&
      (NAME =~ "*nic_mac/*" || NAME =~ "*nic/u_phy_status_sync/stage_q_reg[0][1]/D" ||
       NAME =~ "*nic/u_phy_status_sync/stage_q_reg[0][2]/D" ||
       NAME =~ "nic_transceiver/u_supervisor/*")}]
  foreach {fifo width} {u_tx_fifo 10 u_tx_csum_fifo 6 u_rx_fifo 14} {
    foreach ptr {rptr wptr} {
      set bits [filter $stages [format {NAME =~ "*/%s/sync_%s/*"} $fifo $ptr]]
      x3_require_count "$fifo $ptr first stages" $bits $width
    }
  }
  foreach e {0 1 2 3 4 5 8 9 10 15} {
    set bits [filter $stages [format {NAME =~ "*/g_events[%d].u_count/sync_gray/*"} $e]]
    x3_require_count "event $e first stages" $bits 8
  }
  set mail [get_cells -hierarchical -filter {IS_SEQUENTIAL && NAME =~ "*nic_mac/u_cdc/*" &&
      (NAME =~ "*/payload_q_reg*" || NAME =~ "*/o_dst_data_reg*")}]
  foreach {box width} {u_rx_limit 44 u_mac_rx_mbx 48 u_tx_cfg_mbx 64 u_pause_ev_mbx 16} {
    foreach reg {payload_q o_dst_data} {
      set bits [filter $mail [format {NAME =~ "*/%s/%s_reg*"} $box $reg]]
      x3_require_count "$box $reg bits" $bits $width
    }
    x3_require_count "$box toggle first stages" [filter $stages [format {NAME =~ "*/%s/sync_*"} $box]] 2
  }
  foreach sync {startup_request startup_reply} {
    set bits [filter $stages [format {NAME =~ "*nic_mac/u_mac/u_recovery/%s/*"} $sync]]
    x3_require_count "$sync first stage" $bits 1
  }
  # Exclude the tied-off PHY status bits. The live total includes 60 pointer
  # bits, 80 event bits, 60 clocked controls and the two raw GT levels.
  x3_require_count "NIC first stages" $stages 202
  set capture [get_pins -of_objects [filter $mail {NAME =~ "*/o_dst_data_reg*"}] -filter {REF_PIN_NAME == D}]
  # The 200 clocked stages and 172 mailbox bits have timed paths.
  set paths [get_timing_paths -from $clocks -to [concat $stages $capture] -max_paths 400 -nworst 1]
  x3_require_count "timed NIC first stages and mailbox bits" $paths 372
  foreach path $paths {
    set endpoint [get_property ENDPOINT_PIN $path]
    # The RX clock-OK sample ends the receive loss path, which is bound tighter.
    set bound 3.0
    if {[string match {*nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg\[0\]\[1\]/D} $endpoint]} {
      set bound 1.5
    }
    if {[get_property REQUIREMENT $path] != $bound || ![string is double -strict [get_property SLACK $path]]} {
      error "X3 CDC missing $bound ns bound on $endpoint"
    }
  }
  set presets [get_pins -hierarchical -filter {NAME =~ "*/chain_q_reg*/PRE"}]
  x3_require_count "MAC reset presets" [filter $presets {NAME =~ "*nic_mac/u_cdc/*"}] 8
  # Receive reset done presets two flops on each of the receive and
  # free-running clocks, and permission presets two on the receive clock.
  set inhibits [filter $presets {NAME =~ "nic_transceiver/u_supervisor/*"}]
  x3_require_count "NIC receive inhibit presets" $inhibits 6
  lassign $clocks core tx rx freerun
  x3_require_bound "NIC permission presets" \
      [filter $inhibits {NAME =~ "*/u_rx_permit_inhibit/*"}] 2 $freerun 3.0
  # A loss of receive reset done must reach the core's clock-OK sampler within
  # two core clocks. It crosses a preset, a clear and a clock domain, and
  # Vivado times only the three segments.
  set chain [get_cells -hierarchical -filter {
      NAME =~ "nic_transceiver/u_supervisor/u_rx_lost/chain_q_reg[1]"}]
  set clock_ok [get_cells -hierarchical -filter {
      NAME =~ "nic_transceiver/u_supervisor/rx_clk_ok_q_reg"}]
  x3_require_count "NIC receive loss flop" $chain 1
  x3_require_count "NIC receive clock-OK flop" $clock_ok 1
  set loss [x3_require_bound "NIC loss presets" \
      [filter $inhibits {NAME =~ "*/u_rx_lost/*"}] 2 $rx 2.0]
  set loss [expr {$loss + [x3_require_bound "NIC clock-OK clear" [get_pins -hierarchical -filter {
      NAME =~ "nic_transceiver/u_supervisor/rx_clk_ok_q_reg/CLR"}] 1 $chain 1.0]}]
  set loss [expr {$loss + [x3_require_bound "NIC clock-OK sample" [get_pins -hierarchical -filter {
      NAME =~ "*nic_mac/u_cdc/u_clk_ok_sync/stage_q_reg[0][1]/D"}] 1 $clock_ok 1.5]}]
  if {$loss >= 2 * [get_property PERIOD $core]} {
    error "X3 CDC receive loss bounds of $loss ns reach two core clocks"
  }
  # A core reset or a reset request must reach the TX domain's samplers within
  # one TX clock, on both assertion paths.
  set request [get_cells -hierarchical -filter {
      NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_req/chain_q_reg[1]"}]
  set reset [get_cells -hierarchical -filter {
      NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_core/chain_q_reg[1]"}]
  set hold [get_cells -hierarchical -filter {
      NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_hold_q_reg[2]"}]
  x3_require_count "NIC TX request flop" $request 1
  x3_require_count "NIC TX core reset flop" $reset 1
  x3_require_count "NIC TX core hold flop" $hold 1
  set preset [x3_require_bound "NIC TX reset presets" \
      [filter $presets {NAME =~ "*nic_mac/u_cdc/u_tx_reset/sync_*"}] 4 $core 3.0]
  set request_path [expr {$preset + [x3_require_bound "NIC TX request sample" \
      [get_pins -hierarchical -filter {
          NAME =~ "*nic_mac/u_cdc/u_tx_reset/req_sample_q_reg[0]/D"}] 1 $request 1.0]}]
  set core_path [expr {$preset + [x3_require_bound "NIC TX core hold presets" \
      [get_pins -hierarchical -filter {
          NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_hold_q_reg*/PRE"}] 3 $reset 1.0]}]
  set core_path [expr {$core_path + [x3_require_bound "NIC TX core sample" \
      [get_pins -hierarchical -filter {
          NAME =~ "*nic_mac/u_cdc/u_tx_reset/core_sample_q_reg[0]/D"}] 1 $hold 1.0]}]
  if {max($request_path, $core_path) >= [get_property PERIOD $tx]} {
    error "X3 CDC TX reset bounds reach one TX clock"
  }
  # The MMCM variants omit u_locked_reset but keep u_userclk_active.
  x3_require_count "CPU GT reset presets" [filter $presets {NAME =~ "*cpu_clock_source/*"}] \
      [expr {$cpu_clk_div <= 2 ? 4 : 2}]
}

# The independent DDR UI reset asynchronously clears the CPU/4 hold chain.
# The same clear pins also see controller_hold_q[15] on CPU/4. Keep that
# recovery check and all fifteen release shifts timed. The block design's
# UI pin is available here after the DDR netlist has been linked.
# fpga/build/ddr_isolation.tcl checks both delays on the related paths
# again after this exception and checks the five CPU-side terminal gates.
proc x3_ddr_reset {} {
  set ui [get_pins ddr_subsystem/ddr_subsys_i/ui_reset]
  set div [get_clocks -of_objects [get_nets divided_clock_by_4]]
  set clears [get_pins -hierarchical -filter {NAME =~ "ddr_hold_q_reg[*]/CLR"}]
  x3_require_count "DDR UI reset pin" $ui 1
  x3_require_count "DDR hold clock" $div 1
  x3_require_count "DDR hold clears" $clears 16
  set stages [get_cells -of_objects $clears -filter {ASYNC_REG}]
  x3_require_count "DDR hold synchronizer stages" $stages 16
  set data [get_pins -of_objects $stages -filter {REF_PIN_NAME == D}]
  x3_require_count "DDR UI reset crossings" \
      [get_timing_paths -through $ui -to $clears -max_paths 16] 16
  set_false_path -through $ui -to $clears
  set recovery [get_timing_paths -from $div -to $clears -max_paths 16]
  set shifts [get_timing_paths -from $div -to $data -max_paths 16]
  x3_require_count "timed controller clears" $recovery 16
  x3_require_count "timed DDR hold shifts" $shifts 15
  # An explicitly queried false path can still be returned without slack.
  foreach path [concat $recovery $shifts] {
    if {[get_property SLACK $path] eq ""} {
      error "X3 CDC untimed DDR hold path to [get_property ENDPOINT_PIN $path]"
    }
  }
}

# The hub is inserted during opt_design. When XPM runs, its clock pins
# are still open and xpm_cdc_gray.tcl substitutes a 1000 ns source period.
# Use the linked DDR auxiliary clock that drives the hub and the actual AXI
# clock. Override only the missing hub launches. XPM already knows the AXI
# launch period. Each FIFO direction needs its own faster-period skew check.
proc x3_jtag_pointers {} {
  set hub [get_clocks -of_objects [get_pins -hierarchical -filter {
      NAME =~ "*u_ddr4_infrastructure/gen_mmcme4.u_mmcme_adv_inst/CLKOUT5"}]]
  set axi [get_clocks -of_objects [get_nets divided_clock_by_4]]
  x3_require_count "debug hub clock" $hub 1
  x3_require_count "JTAG AXI clock" $axi 1
  set hub_period [get_property PERIOD $hub]
  set skew [expr {min($hub_period, [get_property PERIOD $axi])}]
  set pins [get_pins -hierarchical -filter {
      NAME =~ "*/jtag_axi_engine_u/*_pntr_cdc_inst/src_gray_ff_reg*/C" ||
      NAME =~ "*/jtag_axi_engine_u/*_pntr_cdc_inst/dest_graysync_ff_reg[0]*/D" ||
      NAME =~ "*/jtag_axi_engine_u/tx_fifo_i/*/gpr1.dout_i_reg[*]/D"}]
  foreach bridge {jtag_to_axi_bridge jtag_axi_ddr} {
    # The synchronized write pointer gates the AXI read of the TX FIFO's
    # distributed RAM. Bound hub writes separately from the AXI read address.
    set data [filter $pins [format {NAME =~ "*/%s/inst/jtag_axi_engine_u/tx_fifo_i/*/gpr1.dout_i_reg[*]/D"} $bridge]]
    x3_require_count "$bridge TX data bits" $data 32
    set_max_delay -datapath_only $skew -from $hub -to $data
    foreach fifo {rx_fifo_i tx_fifo_i rd_cmd_fifo_i wr_cmd_fifo_i} {
      foreach ptr {rd wr} {
        set bus [filter $pins [format {NAME =~ "*/%s/inst/jtag_axi_engine_u/%s/*/%s_pntr_cdc_inst/*"} $bridge $fifo $ptr]]
        set src [filter $bus {REF_PIN_NAME == C}]
        set dst [filter $bus {REF_PIN_NAME == D}]
        if {[llength $src] < 2 || [llength $src] != [llength $dst]} {
          error "Incomplete JTAG pointer on $bridge/$fifo/$ptr"
        }
        # The hub reads RX and writes TX and both command FIFOs.
        if {($fifo eq "rx_fifo_i") == ($ptr eq "rd")} {
          set_max_delay -datapath_only $hub_period -from $src -to $dst
        }
        set_bus_skew $skew -from $src -to $dst
      }
    }
  }
}

x3_check_nic $cpu_clk_div
x3_ddr_reset
x3_jtag_pointers
