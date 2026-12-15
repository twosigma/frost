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

module issue_lane_tag_bit_formal (
    input logic [1:0] i_valid,
    input logic [1:0] i_tag,
    input logic i_take,
    input logic i_fired,
    input logic i_held
);
  logic [1:0] generic_tag, xilinx_tag, expected;
  generic_pair generic_dut (
      .i_valid,
      .i_tag,
      .i_take,
      .i_fired,
      .i_held,
      .o_tag(generic_tag)
  );
  issue_lane_tag_pair xilinx_dut (
      .i_valid,
      .i_tag,
      .i_take,
      .i_fired,
      .i_held,
      .o_tag(xilinx_tag)
  );

  // Use the first free CDB lane. Include lane 1 busy alone, even though
  // the arbiter normally packs its first winner into lane 0.
  always_comb begin
    case ({
      i_valid, i_take
    })
      3'b000, 3'b100: expected = {i_tag[1], i_held};
      3'b001, 3'b101: expected = {i_tag[1], i_fired};
      3'b010: expected = {i_held, i_tag[0]};
      3'b011: expected = {i_fired, i_tag[0]};
      default: expected = i_tag;
    endcase
    assert (generic_tag == expected);
    assert (xilinx_tag == expected);
    assert (xilinx_tag == generic_tag);
  end
  for (genvar row = 0; row < 8; row++) begin : gen_witness
    always_comb begin
      cover ({i_valid, i_take} == 3'(row) && i_fired != i_held &&
             (i_valid == 2'b11 ? i_tag == 2'b10 : generic_tag != i_tag) &&
             generic_tag == xilinx_tag);
    end
  end
endmodule

// The independent frontend needs the imported port declarations. The SBY
// script replaces this interface with the flattened generic pair.
module generic_pair (
    input logic [1:0] i_valid,
    input logic [1:0] i_tag,
    input logic i_take,
    input logic i_fired,
    input logic i_held,
    output logic [1:0] o_tag
);
endmodule
