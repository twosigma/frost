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

// Evaluate at a live normal or collapsed IF accept. A leading fault stops
// delivery. Only an effective full window needs the second response, which
// may itself report a fault. A promoted prediction uses the full width.
function automatic logic qualified_fetch_window(input logic [1:0] matched, input logic fault0_eff,
                                                input logic short_win, input logic span_tail,
                                                input logic word1_ready, input logic fault1);
  qualified_fetch_window = fault0_eff ||
      (matched[0] && (short_win || span_tail || (word1_ready && (fault1 || matched[1]))));
endfunction

function automatic logic coherent_fetch_window(
    input logic [63:0] words, input logic [riscv_pkg::ImemFetchSidebandWidth-1:0] metadata,
    input logic fault0_eff, input logic short_win, input logic span_tail, input logic word1_ready,
    input logic fault1);
  localparam int Width = riscv_pkg::ImemSidebandWidth;
  logic [1:0] matched;
  matched[0] = metadata[0+:Width] == riscv_pkg::imem_make_sideband(words[31:0]);
  matched[1] = metadata[Width+:Width] == riscv_pkg::imem_make_sideband(words[63:32]);
  coherent_fetch_window =
      qualified_fetch_window(matched, fault0_eff, short_win, span_tail, word1_ready, fault1);
endfunction
