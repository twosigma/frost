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

# Places each clock-domain synchroniser's flip-flops together. config.mk runs
# this after global placement, which pulls a chain's first stage towards the
# logic that drives it and its last stage towards the logic that it drives, so
# the wire between two stages can span over a millimetre. That wire's delay
# comes out of the time the first stage has to resolve. Each chain moves to
# its last stage, with the gates that drive only that chain, and detailed
# placement then spreads the cells over legal sites.
#
# Chains are found by the names that hw/rtl gives synchronisers: cdc_sync's
# stage_q, cdc_reset_sync's chain_q, name_sync1 and name_sync2 pairs, and
# name_sync vectors. A chain counts only if each stage drives the next one,
# directly or through gates, so a data register with such a name stays put.

# The chain and stage that a flip-flop's name says it holds, or {}. The
# netlist names a flip-flop after its register and cell, with the brackets
# escaped, for example a.b.stage_q\[1\]\[0\]$_SDFF_PP0_, which is stage 1 of
# bit 0 of a.b.stage_q.
proc frost_sync_stage { name } {
  regsub {\$_.*$} [string map {\\ ""} $name] "" register
  if { [regexp {^(.*\.stage_q)\[(\d+)\]\[(\d+)\]$} $register -> chain stage bit] } {
    return [list "$chain\[\]\[$bit\]" $stage]
  }
  if { [regexp {^(.*\.(?:stage|chain)_q)\[(\d+)\]$} $register -> chain stage] } {
    return [list $chain $stage]
  }
  if { [regexp {^(.*_sync)([12])(\[\d+\])?$} $register -> chain stage bit] } {
    return [list $chain$bit [expr { $stage - 1 }]]
  }
  if { [regexp {^(.*_sync(?:_q)?)\[(\d+)\]$} $register -> chain stage] } {
    return [list $chain $stage]
  }
  return {}
}

# Whether a name could hold a stage, a cheap test for every instance.
proc frost_sync_candidate { name } {
  return [regexp {stage_q|chain_q|_sync} $name]
}

# Netlist access. tests/test_asic_flow.py replaces these.

# Every instance whose name could make it part of a chain.
proc frost_sync_candidates {} {
  set candidates {}
  foreach inst [[ord::get_db_block] getInsts] {
    if { [frost_sync_candidate [$inst getName]] } {
      lappend candidates $inst
    }
  }
  return $candidates
}

proc frost_sync_name { inst } {
  return [$inst getName]
}

proc frost_sync_is_register { inst } {
  global frost_sync_register_cells
  if { ![info exists frost_sync_register_cells] } {
    set frost_sync_register_cells [dict create]
    foreach register [all_registers -cells] {
      dict set frost_sync_register_cells [get_property $register ref_name] 1
    }
  }
  return [dict exists $frost_sync_register_cells [[$inst getMaster] getName]]
}

proc frost_sync_is_gate { inst } {
  return [expr { ![[$inst getMaster] isBlock] && ![frost_sync_is_register $inst] }]
}

# The instances that drive inst's inputs. Ports drive no instance.
proc frost_sync_drivers { inst } {
  set drivers {}
  foreach input [$inst getITerms] {
    set net [$input getNet]
    if { ![$input isInputSignal] || $net eq "NULL" } {
      continue
    }
    foreach pin [$net getITerms] {
      if { [$pin isOutputSignal] } {
        lappend drivers [$pin getInst]
      }
    }
  }
  return $drivers
}

# The instances that inst's outputs drive, and "port" for a port.
proc frost_sync_sinks { inst } {
  set sinks {}
  foreach output [$inst getITerms] {
    set net [$output getNet]
    if { ![$output isOutputSignal] || $net eq "NULL" } {
      continue
    }
    foreach pin [$net getITerms] {
      if { [$pin isInputSignal] } {
        lappend sinks [$pin getInst]
      }
    }
    if { [llength [$net getBTerms]] } {
      lappend sinks port
    }
  }
  return $sinks
}

proc frost_sync_location { inst } {
  return [$inst getLocation]
}

proc frost_sync_move { inst location } {
  $inst setLocation {*}$location
}

proc frost_sync_microns { distance } {
  return [ord::dbu_to_microns $distance]
}

# Whether source drives sink, directly or through gates. A synchroniser has
# only a reset gate or so between its stages, so the search stops at 100 gates.
proc frost_sync_reaches { source sink } {
  set seen [dict create]
  set queue [list $sink]
  while { [llength $queue] && [dict size $seen] < 100 } {
    set queue [lassign $queue inst]
    foreach driver [frost_sync_drivers $inst] {
      if { $driver eq $source } {
        return 1
      }
      if { ![dict exists $seen $driver] && [frost_sync_is_gate $driver] } {
        dict set seen $driver 1
        lappend queue $driver
      }
    }
  }
  return 0
}

# A chain's flip-flops and the gates that drive nothing but its inputs.
proc frost_sync_cells { flops } {
  set cells [dict create]
  foreach flop $flops {
    dict set cells $flop 1
  }
  set queue $flops
  while { [llength $queue] } {
    set queue [lassign $queue inst]
    foreach driver [frost_sync_drivers $inst] {
      if { [dict exists $cells $driver] || ![frost_sync_is_gate $driver] } {
        continue
      }
      set private 1
      foreach sink [frost_sync_sinks $driver] {
        if { ![dict exists $cells $sink] } {
          set private 0
          break
        }
      }
      if { $private } {
        dict set cells $driver 1
        lappend queue $driver
      }
    }
  }
  return [dict keys $cells]
}

proc frost_place_synchronizers {} {
  set chains [dict create]
  set duplicated [dict create]
  foreach inst [frost_sync_candidates] {
    set id [frost_sync_stage [frost_sync_name $inst]]
    if { $id eq "" || ![frost_sync_is_register $inst] } {
      continue
    }
    lassign $id chain stage
    if { [dict exists $chains $chain $stage] } {
      dict set duplicated $chain 1
    }
    dict set chains $chain $stage $inst
  }

  set placed 0
  set flip_flops 0
  set gates 0
  set longest 0
  foreach chain [lsort [dict keys $chains]] {
    set stages [dict get $chains $chain]
    set flops {}
    for { set stage 0 } { [dict exists $stages $stage] } { incr stage } {
      lappend flops [dict get $stages $stage]
    }
    set wired [expr {
      ![dict exists $duplicated $chain] && [llength $flops] >= 2
      && [llength $flops] == [dict size $stages]
    }]
    for { set stage 1 } { $wired && $stage < [llength $flops] } { incr stage } {
      set wired [frost_sync_reaches [lindex $flops $stage-1] [lindex $flops $stage]]
    }
    if { !$wired } {
      puts "place_synchronizers: left $chain alone: not a chain of two or more stages"
      continue
    }
    lassign [frost_sync_location [lindex $flops end]] x y
    foreach flop $flops {
      lassign [frost_sync_location $flop] flop_x flop_y
      set longest [expr { max($longest, abs($flop_x - $x) + abs($flop_y - $y)) }]
    }
    set cells [frost_sync_cells $flops]
    foreach cell $cells {
      frost_sync_move $cell [list $x $y]
    }
    incr placed
    incr flip_flops [llength $flops]
    incr gates [expr { [llength $cells] - [llength $flops] }]
  }
  if { !$placed } {
    error "place_synchronizers: found no synchroniser chain"
  }
  puts [format "place_synchronizers: moved %d chains (%d flip-flops, %d gates) to\
    their last stages, from up to %.1f um away" \
    $placed $flip_flops $gates [frost_sync_microns $longest]]
}

# OpenROAD runs this file as a flow step; tests source it for its procedures.
if { [llength [info commands ord::get_db_block]] } {
  frost_place_synchronizers
}
