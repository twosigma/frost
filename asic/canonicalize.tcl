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

# Yosys commands that ORFS runs after elaborating the design
# (SYNTH_CANONICALIZE_TCL).

# Save an independent inventory from the elaborated hierarchy, before
# flattening, memory reduction and dead logic removal. In Yosys, =* %C
# selects instances of defined modules, including Liberty black boxes.
# Dump just those instances and the arrays in the RAM wrappers.
proc frost_write_inventory { top filename } {
  set hierarchy [tee -q -s result.string dump -m =* %C */m:gen_array.memory]
  set children {}
  set memories {}
  foreach line [split $hierarchy "\n"] {
    if { [regexp {^module (\S+)$} $line -> module] } {
      continue
    }
    if { [regexp {^  cell (\S+) \\(\S+)$} $line -> master name] } {
      dict lappend children $module [list $name $master]
    } elseif { [regexp {^  memory (?:width (\d+) )?size (\d+) \\gen_array\.memory$} $line -> width rows] } {
      if { $width eq "" } { set width 1 }
      if { $width * $rows > 4096 } {
        dict set memories $module [list $rows $width]
      }
    }
  }
  # Walk each occurrence of a parameterized module, even when several
  # banks instantiate the same definition. Match Yosys's dotted paths.
  set pending [list [list "\\$top" ""]]
  set macros {}
  set arrays {}
  while { [llength $pending] } {
    lassign [lindex $pending end] module prefix
    set pending [lrange $pending 0 end-1]
    if { [dict exists $memories $module] } {
      lappend arrays "${prefix}gen_array.memory [dict get $memories $module]"
    }
    if { ![dict exists $children $module] } { continue }
    foreach child [dict get $children $module] {
      lassign $child name master
      if { [regexp {^\\(sram_\w+)$} $master -> macro] } {
        lappend macros "macro $prefix$name $macro"
      } else {
        lappend pending [list $master "$prefix$name."]
      }
    }
  }
  if { ![llength $macros] } { error "no SRAM macros in elaborated $top" }

  # A newly inferred array could itself be a missing macro. Require the
  # approved exceptions to match the elaborated paths and dimensions.
  set file [open [file dirname [info script]]/array_exceptions.txt r]
  set allowed [split [string trim [read $file]] "\n"]
  close $file
  set unexpected {}
  foreach array $arrays {
    set index [lsearch -exact $allowed $array]
    if { $index < 0 } {
      lappend unexpected $array
    } else {
      set allowed [lreplace $allowed $index $index]
    }
  }
  if { [llength $unexpected] || [llength $allowed] } {
    error "large wrapper arrays differ from approved exceptions: unexpected [lsort $unexpected], missing [lsort $allowed]"
  }
  set file [open $filename w]
  foreach line [lsort $macros] { puts $file $line }
  foreach line [lsort $arrays] { puts $file "array $line" }
  close $file
}
frost_write_inventory $::env(DESIGN_NAME) $::env(RESULTS_DIR)/1_1_expected_srams.txt

# Keep the 10G RX parser's state encoding, as tests/test_run_yosys.py does:
# FSM recoding would expand its symbolic transitions into a table.
setattr -set fsm_encoding {"none"} *eth10g_mac_rx*/w:state

# Map one service engine definition for the home's result slots.
# OpenROAD links a hardware instance for each slot.
setattr -mod -set keep_hierarchy 1 *coherence_home_engine

# The cached fetch provider stores a 256-bit L1I response in eight word
# banks. Reducing the word address to one row removes consumers of bits
# 255:32 and three tiles per L1I way. Preserve all eight words and their
# sidebands, and the independent lengths of packets queued in the RX MAC.
# Simplify addresses and enables before mapping the arrays to flops.
select -set frost_fetch */c:cached_fetch %M
select -set frost_rx *eth10g_mac_rx*
select -assert-count 2 @frost_fetch */m:direct_data_q */m:direct_sb_q %u %i
select -assert-count 1 @frost_rx */m:packet_length %i
yosys proc @frost_fetch @frost_rx
opt -full @frost_fetch @frost_rx
wreduce @frost_fetch @frost_rx
opt -full @frost_fetch @frost_rx
memory_map @frost_fetch */m:direct_data_q */m:direct_sb_q %u %i
memory_map @frost_rx */m:packet_length %i
select -assert-none @frost_fetch */m:direct_data_q */m:direct_sb_q %u %i
select -assert-none @frost_rx */m:packet_length %i
opt -full @frost_fetch @frost_rx
select -unset frost_fetch
select -unset frost_rx
