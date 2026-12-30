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


# Both shipping boards instantiate the common hardware DDR boundary. A
# disabled DDR or independent CPU clock needs a different inventory.
namespace eval frost_ddr {
  proc require {what pins count} {
    if {[llength [lsort -unique $pins]] != $count || [llength $pins] != $count} {
      error "DDR isolation expected $count distinct $what, got $pins"
    }
    return $pins
  }

  proc paths {from sinks routed} {
    if {![llength $from] || ![llength $sinks]} {error "Empty DDR path group"}
    set names [lsort [get_property NAME $sinks]]
    foreach kind {min max} {
      set found [get_timing_paths -quiet -delay_type $kind -from $from -to $sinks \
          -max_paths [llength $sinks] -nworst 1]
      set endpoints {}
      foreach path $found {
        set value [get_property SLACK $path]
        if {![string is double -strict $value] || ($routed && $value < 0)} {
          error "DDR isolation failed $kind path $path"
        }
        lappend endpoints [get_property ENDPOINT_PIN $path]
      }
      set endpoints [lsort $endpoints]
      if {$endpoints ne $names} {
        # Vivado prints only the first 500 objects of a collection. Name
        # the difference instead of the whole group.
        set seen [dict create]
        foreach pin $endpoints {dict incr seen $pin}
        set missing [lmap pin $names {expr {[dict exists $seen $pin] ? [continue] : $pin}}]
        error "Incomplete DDR $kind paths from $from: [llength $endpoints] paths for\
            [llength $names] sinks, missing [lrange $missing 0 19]"
      }
    }
  }

  # A RAMB36E2 written one bit wide checks its write enable only on WEA[0].
  # Synthesis ties WEA[3:1] to the same net, but their only arc is the
  # wire, so no constrained path ends there, although all_fanout lists
  # them. Such a pin is covered by a checked pin of the same cell on the
  # same net; any other load stays a sink, and the path check rejects it
  # unless it has both paths.
  proc checked {leaves} {
    set sinks {}
    set unchecked {}
    foreach pin $leaves {
      set arcs [get_timing_arcs -quiet -to $pin]
      if {[llength $arcs] && [lsort -unique [get_property TYPE $arcs]] eq "wire"} {
        lappend unchecked $pin
      } else {
        lappend sinks $pin
      }
    }
    if {![llength $unchecked]} {return $leaves}
    set covered [dict create]
    foreach pin $sinks {
      dict set covered [get_cells -of_objects $pin] [get_nets -of_objects $pin] 1
    }
    set tied 0
    foreach pin $unchecked {
      set net [get_nets -of_objects $pin]
      if {[llength $net] == 1 && [dict exists $covered [get_cells -of_objects $pin] $net]} {
        incr tied
      } else {
        lappend sinks $pin
      }
    }
    puts "DDR distribution: $tied loads without a timing check share a checked pin's net"
    return $sinks
  }

  proc check {board stage} {
    set routed [expr {$stage eq "final"}]
    set root [require boundary [get_cells -hierarchical -filter {NAME =~ "*/frost_processor/ddr_boundary"}] 1]
    set raw [require mask [get_cells -hierarchical -filter {NAME =~ "*/ddr_boundary/*mask_q_reg*" && REF_NAME =~ FD*}] 1]
    set shifts [require releases [get_cells -hierarchical -filter {
        NAME =~ "*/ddr_boundary/*release_q_reg*" && ASYNC_REG && REF_NAME =~ FD*}] 4]
    set samples [require samplers [get_cells -hierarchical -filter {
        NAME =~ "*/ddr_boundary/*sample_q_reg*" && ASYNC_REG && REF_NAME =~ FD*}] 2]
    set dist [get_cells -hierarchical -filter {
        NAME =~ "*/ddr_boundary/*distribution_q_reg*" && REF_NAME =~ FD*}]
    if {![llength $dist]} {error "Missing DDR distribution register"}
    set mask [get_pins -of_objects $raw -filter {REF_PIN_NAME == Q}]
    set s0 [require first [filter $samples {NAME =~ "*sample_q_reg[0]"}] 1]
    set s1 [require second [filter $samples {NAME =~ "*sample_q_reg[1]"}] 1]
    set first [get_pins -of_objects $s0 -filter {REF_PIN_NAME == D}]
    set out [require masks [get_pins -of_objects $root -filter {REF_PIN_NAME =~ "o_controls[*]"}] 5]

    # Walk *through* combinational logic and hierarchy. Only the first
    # sampler D and sinks downstream of the five terminal gates are legal.
    set expected [list [get_property NAME $first]]
    foreach gate $out {
      # Compare registers so clock and asynchronous pins identify the same cell.
      set upstream [all_fanin -flat -startpoints_only -only_cells $gate]
      if {$raw ni $upstream} {error "Missing raw protection on $gate"}
      set has_copy 0
      foreach replica $dist {if {$replica in $upstream} {set has_copy 1}}
      if {!$has_copy} {error "Missing transport protection on $gate"}
      set loads [all_fanout -flat -endpoints_only $gate]
      if {![llength $loads]} {error "No DDR receiver on $gate"}
      lappend expected {*}[get_property NAME $loads]
    }
    set actual [all_fanout -flat -endpoints_only $mask]
    if {[lsort -unique [get_property NAME $actual]] ne [lsort -unique $expected]} {
      error "Unapproved transitive DDR mask fanout $actual"
    }

    foreach {source destination} [list $raw $s0 $s0 $s1 $s1 $dist] {
      set q [get_pins -of_objects $source -filter {REF_PIN_NAME == Q}]
      set ds [require captures [get_pins -of_objects $destination -filter {REF_PIN_NAME == D}] \
          [llength $destination]]
      set loads [get_pins -leaf -of_objects [get_nets -segments -of_objects $q] -filter {DIRECTION == IN}]
      foreach d $ds {
        if {$d ni $loads} {error "Logic between $q and $d"}
      }
      if {$source ne $raw && [lsort $loads] ne [lsort $ds]} {error "Extra sampler load on $q"}
      paths $source $ds $routed
    }
    foreach replica $dist {
      set q [get_pins -of_objects $replica -filter {REF_PIN_NAME == Q}]
      set leaves [all_fanout -flat -endpoints_only $q]
      paths $replica [checked $leaves] $routed
    }
    set controls [require catchers [get_pins -of_objects [concat $raw $shifts] \
        -filter {REF_PIN_NAME == CLR || REF_PIN_NAME == PRE}] 5]
    set clk [require clock [get_clocks -of_objects [get_pins -of_objects $raw -filter {REF_PIN_NAME == C}]] 1]
    if {$board eq "x3" || ([info exists ::env(FROST_RVY)] && $::env(FROST_RVY) eq "1")} {
      set div [require div4 [get_clocks -of_objects [get_nets divided_clock_by_4]] 1]
      set hold [require holds [get_cells -hierarchical -filter {
          NAME =~ "ddr_hold_q_reg[*]" && ASYNC_REG}] 16]
      set clears [require clears [get_pins -of_objects $hold -filter {REF_PIN_NAME == CLR}] 16]
      if {$board eq "x3"} {
        paths $div $clears $routed
      } elseif {$stage eq "link"} {
        # The button, lock and UI reset reach only the asynchronous clears.
        # Keep the shifts, fabric release and every downstream clear timed.
        set ui [require ui_reset [get_pins gen_real_ddr.ddr_subsystem/ddr_subsys_i/ui_reset] 1]
        set lock [require LOCKED [get_pins u_clock_gen/u_mmcm/LOCKED] 1]
        set_false_path -through $ui -to $clears
        set_false_path -from [get_ports cpu_reset] -to $clears
        set_false_path -through $lock -to $clears
      }
      set shift [get_pins -of_objects $hold -filter {REF_PIN_NAME == D && NAME !~ "*ddr_hold_q_reg[0]/D"}]
      paths $div [require hold_shifts $shift 15] $routed
      # Synchronous release from cpu_side_aresetn. Keep recovery and removal.
      paths $clk $controls $routed
    } elseif {$stage eq "link"} {
      # Only the button and MMCM LOCKED are asynchronous here.
      set lock [require LOCKED [get_pins u_clock_gen/u_mmcm/LOCKED] 1]
      set_false_path -from [get_ports cpu_reset] -to $controls
      set_false_path -through $lock -to $controls
    }
    set shift_ds [get_pins -of_objects $shifts -filter {REF_PIN_NAME == D}]
    set timed [filter $shift_ds {NAME !~ "*release_q_reg[0]/D"}]
    paths $clk [require shifts $timed 3] $routed
    paths $clk [get_pins -of_objects $raw -filter {REF_PIN_NAME == D}] $routed
  }
}
