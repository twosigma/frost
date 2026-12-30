/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

// Set each module's proof scope explicitly; the connected model retains the
// CPU contracts and proves the home interface contracts.
`define SYNTHESIS
`include "cache_perf_pkg.sv"
`include "coherence_pkg.sv"
`include "cache_tag_merge.sv"
`include "coherence_read_stream.sv"
`include "coherence_put_endpoint.sv"
`include "coherence_read_owners.sv"
`include "coherence_miss_credit.sv"
`include "coherence_read_flags.sv"
`include "coherence_grant_select.sv"
`include "coherence_read_select.sv"
`undef SYNTHESIS
`define FORMAL
`include "coherence_request_endpoint.sv"
`define STREAM_UNBOUNDED_PROOF
`define LOCAL_ATOMIC_PROOF
`define READ_OWNER_PROOF
`define SNAPSHOT_OWNER_PROOF
`define GRANT_OWNER_PROOF
`define GRANT_LINE_PROOF
`include "coherence_read_payload.sv"
`include "coherence_l1d_page_filter.sv"
`include "coherence_l1d.sv"
`undef FORMAL
`define SYNTHESIS
`include "coherence_store_buffer.sv"
`include "coherence_array.sv"
`undef SYNTHESIS
`define FORMAL
`define COHERENCE_HOME_CONTROL
`define HOME_SERIAL_PROOF
`include "coherence_seat_select.sv"
`include "coherence_work_select.sv"
`include "coherence_home_endpoint.sv"
`include "coherence_d_arbiter.sv"
`include "coherence_home_completions.sv"
`include "sdp_block_ram.sv"
`include "sdp_packed_tag_uram.sv"
`include "sdp_ram_byte_en.sv"
`include "coherence_home_array.sv"
`include "coherence_home_engine.sv"
`include "coherence_home.sv"
`include "coherence_home_grant_formal.sv"
`include "coherence_l1d_home_formal.sv"
