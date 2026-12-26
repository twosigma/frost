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

// verilog_syntax: parse-as-module-body
// Clocks from a launch to o_valid. The FMA has one entry and one
// output stage. Converting a narrow input adds two stages, even if
// the other operand is already wide. Iterative lanes use no fixed slot.
localparam int FmaLatency  = riscv_pkg::FpPipeDepth + 2;
localparam int WideLatency = FmaLatency + 2;
localparam int MaxLatency  = WideLatency > 11 ? WideLatency : 11;

function automatic logic [4:0] service_latency(input logic [2:0] kind, input logic [1:0] aw,
                                               input logic [1:0] bw, input logic [1:0] dw);
  case (kind)
    0: return aw != dw || bw != dw ? 5'(WideLatency) : 5'(FmaLatency);
    1: return 5'd4;
    3: return 5'd8;
    4: return 5'd10;
    5: return aw < dw ? 5'd4 : 5'd11;
    6: return 5'd6;
    7: return riscv_pkg::VectorZvfbfmin ? 5'd9 : 5'd2;
    default: return 5'd0;
  endcase
endfunction
