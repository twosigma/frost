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

// A lane's two grants select the live producers. A held or injected result
// must come through the tree, even when both live values are changing.
module cdb_live_value_restore_formal #(
    localparam int unsigned MaxWidth = riscv_pkg::RVY ? riscv_pkg::ValW : 65
) (
    input logic [1:0] i_select_alu,
    input logic [1:0] i_select_alu2,
    input logic [MaxWidth-1:0] i_alu,
    input logic [MaxWidth-1:0] i_alu2,
    input logic [MaxWidth-1:0] i_tree0,
    input logic [MaxWidth-1:0] i_tree1
);
  for (genvar lane = 0; lane < 2; lane++) begin : gen_lane
    wire  [MaxWidth-1:0] tree = lane == 0 ? i_tree0 : i_tree1;
    logic [MaxWidth-1:0] expected;
    always_comb begin
      case ({
        i_select_alu2[lane], i_select_alu[lane]
      })
        2'b00:   expected = tree;
        2'b10:   expected = i_alu2;
        default: expected = i_alu;  // Also check ALU priority on conflicting grants.
      endcase
    end
    for (genvar size = 0; size < 5; size++) begin : gen_size
      localparam int unsigned Width = size == 0 ? 1 : size == 1 ? 7 : size == 2 ? 32 :
          size == 3 ? riscv_pkg::FLEN : MaxWidth;
      logic [Width-1:0] value;
      cdb_live_value_restore #(
          .WIDTH(Width)
      ) dut (
          .i_tree_fallback_value(tree[Width-1:0]),
          .i_select_alu_live(i_select_alu[lane]),
          .i_alu_live_value(i_alu[Width-1:0]),
          .i_select_alu2_live(i_select_alu2[lane]),
          .i_alu2_live_value(i_alu2[Width-1:0]),
          .o_value(value)
      );
      always_comb assert (value == expected[Width-1:0]);
    end
  end

  wire distinct_words = i_alu == MaxWidth'(65'h1_a5a5_a5a5_a5a5_a5a5) &&
      i_alu2 == MaxWidth'(65'h0_5a5a_5a5a_5a5a_5a5a) &&
      i_tree0 == MaxWidth'(65'h0_f00f_f00f_f00f_f00f) &&
      i_tree1 == MaxWidth'(65'h1_0ff0_0ff0_0ff0_0ff0);
  always_comb begin
    cover (distinct_words && i_select_alu == 0 && i_select_alu2 == 0);
    cover (distinct_words && i_select_alu == 1 && i_select_alu2 == 2);
    cover (distinct_words && i_select_alu == 2 && i_select_alu2 == 1);
  end
endmodule
