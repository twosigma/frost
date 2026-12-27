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

// Two combinational stages of a four-DSP integer matrix row pair.
// In the executor the five partial sums cross a register boundary.
// The reduction proof wires them straight through to check both stages
// against independent unpacked products in a single cycle.
module vec_matrix_int_reduce (
    input logic i_is_i16,
    input logic [3:0][35:0] i_prod,
    output logic [31:0] o_pair0_even,
    output logic [18:0] o_pair1_even,
    output logic [18:0] o_pair0_odd,
    output logic [31:0] o_pair1_odd,
    output logic [1:0] o_corr_odd,
    input logic [31:0] i_pair0_even,
    input logic [18:0] i_pair1_even,
    input logic [18:0] i_pair0_odd,
    input logic [31:0] i_pair1_odd,
    input logic [1:0] i_corr_odd,
    output logic [31:0] o_dot_even,
    output logic [31:0] o_dot_odd
);
  logic [31:0] even_a0, even_b0, odd_a1, odd_b1;
  logic odd_cin1;
  logic [1:0] corr_odd_d;

  // At t4, fold two low-product borrows into the odd pair adders.
  // Count the other two for the next stage.
  assign even_a0 = i_is_i16 ? i_prod[0][31:0] : {{14{i_prod[0][17]}}, i_prod[0][17:0]};
  assign even_b0 = i_is_i16 ? i_prod[1][31:0] : {{14{i_prod[1][17]}}, i_prod[1][17:0]};
  assign o_pair0_even = even_a0 + even_b0;
  assign o_pair1_even = i_is_i16 ? 19'd0 :
          ({i_prod[2][17], i_prod[2][17:0]} + {i_prod[3][17], i_prod[3][17:0]});

  assign o_pair0_odd = i_is_i16 ? 19'd0 :
          ({i_prod[0][35], i_prod[0][35:18]} +
           {i_prod[1][35], i_prod[1][35:18]} +
           {18'd0, i_prod[0][17]});
  assign odd_a1 = i_is_i16 ? i_prod[2][31:0] : {{14{i_prod[2][35]}}, i_prod[2][35:18]};
  assign odd_b1 = i_is_i16 ? i_prod[3][31:0] : {{14{i_prod[3][35]}}, i_prod[3][35:18]};
  assign odd_cin1 = i_is_i16 ? 1'b0 : i_prod[2][17];
  assign o_pair1_odd = odd_a1 + odd_b1 + {31'd0, odd_cin1};
  assign corr_odd_d = i_is_i16 ? 2'd0 : ({1'b0, i_prod[1][17]} + {1'b0, i_prod[3][17]});
  assign o_corr_odd = corr_odd_d;

  // At t5, combine the registered pairs modulo 2^32.
  assign o_dot_even = i_pair0_even + {{13{i_pair1_even[18]}}, i_pair1_even};
  assign o_dot_odd = {{13{i_pair0_odd[18]}}, i_pair0_odd} + i_pair1_odd + {30'd0, i_corr_odd};
endmodule
