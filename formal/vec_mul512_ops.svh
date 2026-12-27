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

// Return {funct6, funct3} for a symbolic operation within a single
// datapath. The high choice bit selects a scalar for either operand form.
// The registry checks these encodings against the instruction decoder.
function automatic logic [8:0] mul_encoding(input int group_id, input logic [2:0] choice);
  logic [5:0] f6;
  logic scalar;
  case (group_id)
    0: f6 = {4'b1001, choice[1:0]};  // Low and high products
    1: f6 = {3'b101, choice[1:0], 1'b1};  // Add and subtract
    2: f6 = 6'h27;  // Fractional
    3: f6 = {4'b1110, choice[1], &choice[1:0]};  // 38, 3a, 3b
    4: f6 = {4'b1111, choice[1:0]};  // Widening MAC
    5: f6 = {3'b101, choice[1:0], 1'b0};  // Packed dots
    default: f6 = 6'd0;
  endcase
  scalar = choice[2] || f6 == 6'h2e || f6 == 6'h3e;
  mul_encoding = {f6, scalar, group_id != 2, 1'b0};
endfunction
