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

# The cached fetch buffer packs all eight words of a cache line into the
# address of each array. Shrinking it to one row makes seven words dead,
# letting synthesis discard 12 of the 16 L1I data macros. Keep the whole
# line and its sideband, and keep distinct lengths for queued RX packets.
# Map just these arrays before ORFS mocks other large inferred memories.
select -set cached_fetch */c:cached_fetch %M
select -set rx_mac *eth10g_mac_rx*
yosys proc @cached_fetch @rx_mac
opt -full @cached_fetch @rx_mac
memory -nomap @cached_fetch @rx_mac
select -set fetch_arrays @cached_fetch */c:direct_data_q */c:direct_sb_q %u %i
select -set lengths @rx_mac */c:packet_length %i
select -assert-count 2 @fetch_arrays
select -assert-count 1 @lengths
memory_map @fetch_arrays @lengths
opt -full @cached_fetch @rx_mac
