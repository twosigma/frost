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

# Setup timing of one stage's database, for asic/orfs.py paths. ORFS's
# `make run` runs this with FROST_PATHS_STAGE set to the database's name:
# 2_floorplan, 3_place, 4_cts, 5_1_grt, or 6_final. The parasitics and clocks
# match the stage's report. Ideal clocks and no wires at floorplan,
# placement estimates and ideal clocks after placement,
# propagated clocks after clock tree synthesis, global routes after global
# routing, and the extracted SPEF at the end.
#
# REPORTS_DIR receives:
#   <stage>_paths.tsv           one path per endpoint per path group
#   <stage>_register_paths.tsv  the worst path between registers for each
#                               pair of core clocks and launching edge
#   <stage>_worst_paths.json    the worst core clock paths, every pin with
#                               its arrival time, in OpenSTA's JSON format
#   <stage>_worst_paths.rpt     the worst paths of each clock, for reading
#
# Both tables have one path per line, with times in ns: the capturing and
# launching clocks, the slack, the arrival times at the startpoint and the
# endpoint, the required time, the clock skew, the cells after the
# startpoint and how many of them are buffers or inverters, and the
# startpoint and endpoint (a register's instance, or a port). The register
# table also includes the launch and capture edge times, without latency.
# Both tables include the full endpoint pin for grouping across path groups.

source $::env(SCRIPTS_DIR)/load.tcl

set frost_stage $::env(FROST_PATHS_STAGE)
load_design $frost_stage.odb $frost_stage.sdc
switch -- $frost_stage {
  2_floorplan {
    # Standard cells are still unplaced.
  }
  3_place {
    estimate_parasitics -placement
  }
  4_cts {
    set_propagated_clock [all_clocks]
    estimate_parasitics -placement
  }
  5_1_grt {
    set_propagated_clock [all_clocks]
    estimate_parasitics -global_routing
  }
  6_final {
    set_propagated_clock [all_clocks]
    read_spef $::env(RESULTS_DIR)/6_final.spef
  }
  default {
    error "FROST_PATHS_STAGE must be 2_floorplan, 3_place, 4_cts, 5_1_grt, or 6_final"
  }
}

# Times in ns, with the digits to keep a slack of a few femtoseconds negative.
proc frost_ns { seconds } {
  return [format %.10g [expr { $seconds * 1e9 }]]
}

# The clock of a path's launching edge. OpenSTA's tag for the path names it
# after the tag index, the scene, and the transition: "12 default ^max
# core_clk ^ ...". Paths from unclocked inputs have no clock edge there.
proc frost_launch_clock { path } {
  set tag [$path tag]
  if { [regexp {^\S+ \S+ \S+ (\S+) [\^v] } $tag -> clock] } {
    return $clock
  }
  return "-"
}

# A path's startpoint or endpoint: the register's instance, or the port.
proc frost_point { pin } {
  set name [get_full_name $pin]
  if { [$pin is_top_level_port] } {
    return $name
  }
  return [file dirname $name]
}

proc frost_columns { } {
  return [join {capture launch slack launched arrival required skew cells \
    buffers startpoint endpoint launch_edge capture_edge endpoint_pin} "\t"]
}

# OpenSTA's full report includes the cycle offsets for paths between clocks.
# ClockEdge.time alone is only the edge's phase within its clock's waveform.
proc frost_clock_edges { path_end } {
  set options {-format full -digits 10}
  sta::parse_report_path_options "frost_clock_edges" options full 1
  tee -quiet -variable report [list sta::report_path_end $path_end]
  set edges {}
  foreach line [split $report "\n"] {
    if { [regexp {(\S+)\s+clock \S+ \((?:rise|fall) edge\)\s*$} $line -> time] } {
      lappend edges $time
    }
  }
  if { [llength $edges] != 2 } {
    error "expected launch and capture clock edges in the register path report"
  }
  return $edges
}

proc frost_row { path_end {edges {- -}} } {
  set path [$path_end path]
  set start_path [$path start_path]
  set start_pin [$start_path pin]
  set capture [$path_end target_clk]
  if { $capture eq "NULL" } {
    set capture "-"
  } else {
    set capture [get_name $capture]
  }
  # Count the cells between the startpoint and the endpoint; the pins run
  # from the endpoint back through the clock tree.
  set cells 0
  set buffers 0
  foreach pin [$path pins] {
    if { $pin eq $start_pin } {
      break
    }
    if { [$pin is_driver] && ![$pin is_top_level_port] } {
      incr cells
      if { [regexp {^(BUF|CLKBUF|INV)_} [get_name [[$pin instance] cell]]] } {
        incr buffers
      }
    }
  }
  # The pins' arrival times leave out the launching edge's time, which the
  # path end's data arrival time includes.
  set arrival [$path_end data_arrival_time]
  set launched [expr { $arrival - ([$path arrival] - [$start_path arrival]) }]
  return [join [list $capture [frost_launch_clock $path] \
    [frost_ns [$path_end slack]] [frost_ns $launched] [frost_ns $arrival] \
    [frost_ns [$path_end data_required_time]] [frost_ns [$path_end clk_skew]] \
    $cells $buffers [frost_point $start_pin] [frost_point [$path_end pin]] \
    {*}$edges [get_full_name [$path_end pin]]] "\t"]
}

set frost_out [open $::env(REPORTS_DIR)/${frost_stage}_paths.tsv w]
puts $frost_out [frost_columns]
foreach path_end [find_timing_paths -path_delay max -group_path_count 100000000 \
  -endpoint_path_count 1] {
  puts $frost_out [frost_row $path_end]
}
close $frost_out

# The requirements of these paths scale with the core period, unlike those
# of paths from and to ports, which also carry the I/O delays. An endpoint
# can have both, and paths from both core clocks, so each pair of clocks is
# searched on its own, with rising and falling launches separate: a path
# with better slack can limit the frequency if it has only half a cycle.
# The registers and SRAM inputs capture on rising edges. A clock's I/O copy
# (constraint.sdc) counts as the clock, and its register as one of the clock's.
# Filter before ranking. Clock objects also launch input paths, which can
# take every slot, even the only slot of a shared register endpoint.
# all_registers -clock can return both clock pins of a dual-clock SRAM.
# Classify the pins themselves, keeping the register on each I/O copy.
proc frost_master_clock { clock } {
  return [regsub {_io$} $clock {}]
}

proc frost_register_paths { channel } {
  set launches [dict create core_clk {} core_clk_div4 {}]
  foreach pin [all_registers -clock_pins] {
    foreach clock [get_property $pin clocks] {
      set master [frost_master_clock [get_name $clock]]
      if { [dict exists $launches $master] } {
        dict lappend launches $master $pin
      }
    }
  }
  foreach capture {core_clk core_clk_div4} {
    set groups [list $capture ${capture}_io]
    set data [all_registers -clock [get_clocks $groups] -data_pins]
    if { ![llength $data] } {
      error "no register endpoints for $capture"
    }
    dict for {launch pins} $launches {
      if { ![llength $pins] } {
        error "no register clock pins for $launch"
      }
      foreach edge {rise fall} {
        set paths [find_timing_paths -path_delay max -${edge}_from $pins \
          -to $data -path_group $groups -group_path_count 1 \
          -endpoint_path_count 1 -sort_by_slack]
        if { ![llength $paths] } {
          puts stderr "No register path from $launch ($edge) to $capture"
          continue
        }
        set path_end [lindex $paths 0]
        set path [$path_end path]
        set target [$path_end target_clk]
        if { $target eq "NULL" || [[[$path start_path] pin] is_top_level_port] ||
             [frost_master_clock [frost_launch_clock $path]] ne $launch ||
             [frost_master_clock [get_name $target]] ne $capture } {
          error "unexpected register path for $launch to $capture"
        }
        puts $channel [frost_row $path_end [frost_clock_edges $path_end]]
      }
    }
  }
}
set frost_out [open $::env(REPORTS_DIR)/${frost_stage}_register_paths.tsv w]
puts $frost_out [frost_columns]
frost_register_paths $frost_out
close $frost_out

# The count is per group. Merge and truncate before OpenSTA writes JSON.
set frost_worst [find_timing_paths -path_delay max -path_group {core_clk core_clk_io} \
  -group_path_count 100 -endpoint_path_count 1 -sort_by_slack]
set frost_options {-format json}
sta::parse_report_path_options "report_checks" frost_options full 0
tee -quiet -file $::env(REPORTS_DIR)/${frost_stage}_worst_paths.json \
  [list sta::report_path_ends [lrange $frost_worst 0 99]]
report_checks -path_delay max -group_path_count 5 -endpoint_path_count 1 \
  -fields {fanout capacitance slew} -digits 3 \
  > $::env(REPORTS_DIR)/${frost_stage}_worst_paths.rpt
