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

// Compile this pair twice from the same production source, once per implementation.
module issue_lane_tag_pair (
    input logic [1:0] i_valid,
    input logic [1:0] i_tag,
    input logic i_take,
    input logic i_fired,
    input logic i_held,
    output logic [1:0] o_tag
);
  for (genvar lane = 0; lane < 2; lane++) begin : gen_lane
    issue_lane_tag_bit #(
        .LANE1(lane == 1)
    ) dut (
        .i_take,
        .i_fired,
        .i_held,
        .i_cdb_valid(i_valid[0]),
        .i_cdb_2_valid(i_valid[1]),
        .i_lane_tag(i_tag[lane]),
        .o_tag(o_tag[lane])
    );
  end
endmodule
