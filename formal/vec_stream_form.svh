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

// The instructions that vec_unit marks as integer streams: a product or a
// reduction that starts at element zero and has work. vec_int_idle assumes that
// only these replace a stream that is still reading, and vec_fp_exclusive proves
// it at issue.
function automatic logic stream_form(input logic [31:0] insn, input logic [15:0] vl,
                                     input logic [15:0] vstart);
  logic [2:0] f3;
  logic [5:0] f6;
  logic product, reduction;
  f3 = insn[14:12];
  f6 = insn[31:26];
  product = (f3 == 2 || f3 == 6) && (f6[5:2] == 4'b1001 || f6[5:3] == 3'b101 || f6[5:3] == 3'b111);
  reduction = (f3 == 2 && f6 < 8) || (f3 == 0 && f6[5:1] == 5'b11000);
  return (product || reduction) && vstart == 0 && vl != 0;
endfunction
