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


# Check launch clocks and distinct stage-zero D pins separately. No
# exception should mask the second stage or the two local GMII paths.
namespace eval frost_nic {
  proc require {label objects count} {
    if {[llength $objects] != $count || [llength [lsort -unique $objects]] != $count} {
      error "NIC recovery expected $count distinct $label, got $objects"
    }
    return $objects
  }

  proc paths {pins clock routed {delay max} {bound 3.0}} {
    require "launch clock" $clock 1
    set period [get_property PERIOD $clock]
    if {![string is double -strict $period] || !($period > 3.0 && $period < Inf)} {
      error "Invalid NIC clock period $period for $clock"
    }
    set seen {}
    # Grouping by launch clock leaves a Tcl list. Restore the pin collection
    # for Vivado and compare the returned endpoints with the original list.
    foreach path [get_timing_paths -delay_type $delay -from $clock -to [get_pins $pins] \
        -nworst 1 -max_paths [llength $pins]] {
      set endpoint [get_property ENDPOINT_PIN $path]
      set requirement [get_property REQUIREMENT $path]
      if {$requirement != $bound} {
        error "NIC recovery $delay requirement on $endpoint was $requirement, expected $bound"
      }
      set slack [get_property SLACK $path]
      if {![string is double -strict $slack] || !($slack > -Inf && $slack < Inf) ||
          ($routed && $slack < 0)} {
        error "NIC recovery invalid $delay margin on $endpoint ($slack)"
      }
      lappend seen $endpoint
    }
    if {[lsort $seen] ne [lsort $pins]} {
      error "NIC recovery $delay launch mismatch from $clock, expected $pins, got $seen"
    }
  }

  variable controls {
    core u_watch_rx_core/u_request 1 core u_watch_tx_core/u_request 1
    core u_rx/u_phase 2 core u_tx/u_phase 2 core u_rx/u_grant 1
    core u_tx/u_grant 1 core u_receipt 1
    tx u_watch_tx_core/u_echo 1 tx u_watch_rx_tx/u_request 1
    tx u_tx_ack 2 tx u_trip 1
    rx u_watch_rx_core/u_echo 1 rx u_watch_rx_tx/u_echo 1 rx u_rx_ack 2
  }

  # OOC profiles pass the actual instance prefix and its own clocks.
  # Use the SoC clock in a split build. Call once per MAC for dual NICs.
  # Existing FIFO, mailbox, event and reset constraints remain in force.
  proc constrain_ooc {mode prefix core tx rx {limit 3.0}} {
    variable controls
    if {$mode ni {standalone integrated gmii}} {error "Unknown NIC mode $mode"}
    set groups {}
    if {$mode ne "standalone"} {
      foreach {source instance width} $controls {
        if {$mode eq "gmii" && [string match "u_watch_rx_tx/*" $instance]} {continue}
        lappend groups $source u_cdc/u_recovery/$instance $width
      }
    }
    if {$mode ne "gmii"} {
      set path u_mac/
      if {$mode eq "standalone"} {
        set path ""
        lappend groups tx gen_internal_watch.u_watch_rx_tx/u_request 1
        lappend groups rx gen_internal_watch.u_watch_rx_tx/u_echo 1
      }
      lappend groups tx ${path}u_recovery/startup_request 1
      lappend groups rx ${path}u_recovery/startup_reply 1 rx ${path}u_recovery/fault_sync 2
    }
    if {$prefix ne ""} {append prefix /}
    foreach {source instance width} $groups {
      set pins [get_pins -hierarchical -filter [format {
          NAME =~ "%s%s/stage_q_reg[0][*]/D"} $prefix $instance]]
      require $instance $pins $width
      set clock [require "$source launch clock" [set $source] 1]
      set capture [get_clocks -of_objects [get_pins -of_objects [get_cells -of_objects $pins] \
          -filter {REF_PIN_NAME == C}]]
      require "$instance capture clock" $capture 1
      if {$limit <= 0 || $limit >= min([get_property PERIOD $clock], [get_property PERIOD $capture])} {
        error "Invalid NIC OOC limit $limit on $instance"
      }
      set_max_delay -datapath_only $limit -from $clock -to $pins
    }
  }

  proc check {board stage} {
    variable controls
    set routed [expr {$stage eq "final"}]
    if {$board eq "x3"} {
      set core [get_clocks clock_from_mmcm]
      set channel [get_cells -hierarchical -filter {REF_NAME == GTYE4_CHANNEL && NAME =~ "nic_transceiver/*"}]
      set macs {nic_mac}
    } else {
      set core [get_clocks -of_objects [get_pins u_clock_gen/u_mmcm/CLKOUT0]]
      set channel [get_cells -hierarchical -filter {REF_NAME == GTYE4_CHANNEL && NAME =~ "u_nic_gty/*"}]
      set macs {nic_mac nic_1g_mac}
      set pcs [get_clocks -of_objects [get_pins {u_eth1g/u_loop_125_sync/stage_q_reg[0][0]/C}]]
      require "management catcher presets" [get_pins -hierarchical -filter {
          NAME =~ "u_eth1g/u_boot_reset/chain_q_reg[*]/PRE"}] 2
    }
    require "GT channel" $channel 1
    set tx [get_clocks -of_objects [get_pins -of_objects $channel -filter {REF_PIN_NAME == TXUSRCLK2}]]
    set rx [get_clocks -of_objects [get_pins -of_objects $channel -filter {REF_PIN_NAME == RXUSRCLK2}]]
    foreach mac $macs {
      set first [get_pins -hierarchical -filter [format {
          NAME =~ "*%s/u_cdc/u_recovery/*/stage_q_reg[0][*]/D"} $mac]]
      require "$mac control D pins" $first 18
      set grouped [dict create]
      foreach {source instance width} $controls {
        set bits [filter $first [format {NAME =~ "*/u_recovery/%s/stage_q_reg[0][*]/D"} $instance]]
        require "$mac $instance" $bits $width
        if {$mac eq "nic_1g_mac" && $source ne "core"} {
          set source [expr {[string match "u_watch_rx_tx/*" $instance] ? "local" : "pcs"}]
        }
        dict lappend grouped $source {*}$bits
      }
      dict for {source pins} $grouped {
        require "$mac $source launches" $pins [dict get {core 9 tx 5 rx 4 pcs 7 local 2} $source]
        if {$source eq "local"} {
          # Both GMII directions use the same PCS clock. Check same-edge
          # hold and next-edge setup on the request and echo.
          paths $pins $pcs $routed min 0.0
          paths $pins $pcs $routed max [get_property PERIOD $pcs]
        } else {
          paths $pins [set $source] $routed
        }
      }
    }
    set startup [get_pins -hierarchical -filter {
        NAME =~ "*nic_mac/u_mac/u_recovery/*/stage_q_reg[0][*]/D"}]
    require "startup and fault stages" $startup 4
    paths [require request [filter $startup {NAME =~ "*/startup_request/*"}] 1] $tx $routed
    paths [require reply [filter $startup {NAME =~ "*/startup_reply/*"}] 1] $rx $routed
    paths [require faults [filter $startup {NAME =~ "*/fault_sync/*"}] 2] $rx $routed
  }
}
