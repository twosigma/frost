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

# POST_PDN_TCL runs even if there were no blocks to place. Check the
# actual linked masters here, before checking the grid. The independent
# elaboration in tests/test_asic_macro_placement.py checks the same design.
proc frost_check_macros { block } {
  set remaining [dict create \
    sram_1w1r_4096x64_m8 9 sram_2rw_4096x64_m8 4 \
    sram_1w1r_1024x64_m8 16 sram_1w1r_1024x20 8 sram_1w1r_1024x18 4 \
    sram_1w1r_512x68 17 sram_1w1r_128x64_m8 16 sram_1w1r_8192x28 4 \
    sram_1w1r_8192x4 8 sram_1w1r_4096x8 8]
  foreach inst [$block getInsts] {
    set master [$inst getMaster]
    if { ![$master isBlock] } { continue }
    set name [$master getName]
    if { ![dict exists $remaining $name] || [dict get $remaining $name] == 0 } {
      error "unexpected block $name at [$inst getName]"
    }
    dict incr remaining $name -1
    # PDNSim checks the terminals already on a net. A missed rule can
    # leave an SRAM supply off that net entirely.
    foreach {pin supply} {vdd VDD gnd VSS} {
      set term [$inst findITerm $pin]
      if { $term eq "NULL" || [$term getNet] eq "NULL" ||
           [[$term getNet] getName] ne $supply } {
        error "[$inst getName]/$pin must connect to $supply"
      }
    }
  }
  dict for {name count} $remaining {
    if { $count != 0 } { error "missing $count instances of $name" }
  }
}

# Only the two BTB payload images and the update RAM may use large
# wrapper arrays. ORFS logs their original dimensions before shrinking.
proc frost_check_arrays { log } {
  set expected [dict create \
    {u_backing_btb.gen_image[0].u_payload_ram} {512 62} \
    {u_backing_btb.gen_image[1].u_payload_ram} {512 62} \
    u_backing_btb.u_update_ram {512 177}]
  while { [gets $log line] >= 0 } {
    if { ![regexp {^Memory (\S+\.gen_array\.memory) has dimensions (\d+) x (\d+) =} \
           $line -> path rows width] || $rows * $width <= 4096 } {
      continue
    }
    if { ![regexp {\.(u_backing_btb\..+)\.u_sram\.gen_array\.memory$} $path -> ram] ||
         ![dict exists $expected $ram] || [dict get $expected $ram] ne [list $rows $width] } {
      error "unexpected wrapper array $path ($rows x $width)"
    }
    dict unset expected $ram
  }
  if { [dict size $expected] } {
    error "missing wrapper arrays: [dict keys $expected]"
  }
}

frost_check_macros [ord::get_db_block]
set frost_log [open $::env(LOG_DIR)/1_2_yosys.log r]
frost_check_arrays $frost_log
close $frost_log
puts "Verified SRAM inventory, wrapper arrays and supply bindings"

# Retain both physical checks, including taps and end caps in short rows.
foreach frost_supply {VDD VSS} {
  check_power_grid -net $frost_supply
}
