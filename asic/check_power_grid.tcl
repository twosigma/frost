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

# POST_PDN_TCL runs even when placement found no blocks. Use the hierarchy
# saved before synthesis, so a block optimized away cannot disappear from
# both sides of the comparison.
proc frost_read_inventory { filename } {
  set file [open $filename r]
  set blocks {}
  set arrays {}
  while { [gets $file line] >= 0 } {
    if { [regexp {^macro (\S+) (sram_\w+)$} $line -> path master] } {
      if { [dict exists $blocks $path] } { error "duplicate SRAM $path" }
      dict set blocks $path $master
    } elseif { [regexp {^array (\S+) (\d+) (\d+)$} $line -> path rows width] } {
      if { [dict exists $arrays $path] } { error "duplicate array $path" }
      dict set arrays $path [list $rows $width]
    } else {
      error "invalid SRAM inventory row: $line"
    }
  }
  close $file
  if { ![dict size $blocks] } { error "no SRAM macros in $filename" }
  return [list $blocks $arrays]
}

proc frost_check_macros { block remaining } {
  foreach inst [$block getInsts] {
    set master [$inst getMaster]
    if { ![$master isBlock] } { continue }
    # OpenDB escapes bus brackets in the Yosys instance paths.
    set path [string map {{\[} {[} {\]} {]}} [$inst getName]]
    set name [$master getName]
    if { ![dict exists $remaining $path] } {
      error "unexpected block $name at $path"
    }
    if { [dict get $remaining $path] ne $name } {
      error "$path uses $name, expected [dict get $remaining $path]"
    }
    dict unset remaining $path
    # PDNSim checks the terminals already on a net. A missed rule can
    # leave an SRAM supply off that net entirely.
    foreach {pin supply} {vdd VDD gnd VSS} {
      set term [$inst findITerm $pin]
      if { $term eq "NULL" || [$term getNet] eq "NULL" ||
           [[$term getNet] getName] ne $supply } {
        error "$path/$pin must connect to $supply"
      }
    }
  }
  if { [dict size $remaining] } {
    error "missing [dict size $remaining] SRAM instances: [dict keys $remaining]"
  }
}

# ORFS logs the original dimensions before reducing large memories.
proc frost_check_arrays { log expected } {
  while { [gets $log line] >= 0 } {
    if { ![regexp {^Memory (\S+\.gen_array\.memory) has dimensions (\d+) x (\d+) =} \
           $line -> path rows width] || $rows * $width <= 4096 } {
      continue
    }
    set instance [string range $path [expr {[string first / $path] + 1}] end]
    if { ![dict exists $expected $instance] ||
         [dict get $expected $instance] ne [list $rows $width] } {
      error "unexpected wrapper array $path ($rows x $width)"
    }
    dict unset expected $instance
  }
  if { [dict size $expected] } {
    error "missing wrapper arrays: [dict keys $expected]"
  }
}

lassign [frost_read_inventory $::env(RESULTS_DIR)/1_1_expected_srams.txt] frost_blocks frost_arrays
frost_check_macros [ord::get_db_block] $frost_blocks
set frost_log [open $::env(LOG_DIR)/1_2_yosys.log r]
frost_check_arrays $frost_log $frost_arrays
close $frost_log
puts "Verified [dict size $frost_blocks] SRAM instances, [dict size $frost_arrays] wrapper arrays and supply bindings"

# Retain both physical checks, including taps and end caps in short rows.
foreach frost_supply {VDD VSS} {
  check_power_grid -net $frost_supply
}
