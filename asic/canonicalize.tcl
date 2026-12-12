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

# Keep the 10G RX parser's state encoding, as tests/test_run_yosys.py does:
# FSM recoding would expand its symbolic transitions into a table.
setattr -set fsm_encoding {"none"} *eth10g_mac_rx*/w:state

# Map one service engine definition for the home's result slots.
# OpenROAD links a hardware instance for each slot.
setattr -mod -set keep_hierarchy 1 *coherence_home_engine

# The cached fetch provider stores a 256-bit L1I response in eight word
# banks. Yosys sees one 512 x 32 memory. Shrinking it to one row in
# ORFS would drop consumers of bits 255:32 and three tiles per L1I way.
# Map this array to flops first. Simplify the bank addresses and write
# enables before expanding the eight ports, then trim unreachable muxes.
select -set frost_fetch */c:cached_fetch %M
select -assert-count 1 @frost_fetch */m:direct_data_q %i
yosys proc @frost_fetch
opt -full @frost_fetch
wreduce @frost_fetch
opt -full @frost_fetch
memory_map @frost_fetch */m:direct_data_q %i
select -assert-none @frost_fetch */m:direct_data_q %i
opt -full @frost_fetch
select -unset frost_fetch
