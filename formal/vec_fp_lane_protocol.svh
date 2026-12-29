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

// The execution lanes can bypass A, but always convert B for a widening
// FMA. The standalone general lane can bypass either operand.
function automatic logic lane_shape(input logic executor, input logic [2:0] k, input logic [1:0] a,
                                    input logic [1:0] b, input logic [1:0] d);
  case (k)
    0:
    return d != 0 && ((a == d && b == d) || (d >= 2 &&
        (a == d || a == d-1) && (b == d-1 || (!executor && b == d))));
    3, 4, 5:
    return (a >= d ? a-d : d-a) <= 1 && (k == 4 || a != 0) &&
        (k == 3 || d != 0) && (k != 5 || a != d);
    7: return 1;
    default: return d != 0;
  endcase
endfunction

// Clocks from the external handshake to the lane output. Zero denotes
// the exclusive divide/root path with a completion from the unit.
function automatic logic [3:0] lane_cycles(input logic [2:0] k, input logic [1:0] a,
                                           input logic [1:0] b, input logic [1:0] d);
  case (k)
    0: return a != d || b != d ? 11 : 9;
    1: return 4;
    2: return 0;
    3: return 8;
    4: return 10;
    5: return a < d ? 4 : 11;
    6: return 6;
    default: return 9;
  endcase
endfunction
