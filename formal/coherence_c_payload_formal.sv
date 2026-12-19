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

// Keep the DUT's arbitrary-mask OR check. For a single source, use a direct
// packet comparison independent of the masking logic. Idle must return zero
// even when every payload bus carries stale data.
module coherence_c_payload_formal #(
    parameter int unsigned WIDTH = 50
) (
    input logic i_rst,
    input logic [2:0] i_selected,
    input logic [WIDTH-1:0] i_first,
    input logic [WIDTH-1:0] i_second,
    input logic [WIDTH-1:0] i_third
);
  logic [WIDTH-1:0] payload;
  coherence_c_payload #(
      .WIDTH(WIDTH)
  ) dut (
      .i_rst,
      .i_selected,
      .i_payload({i_third, i_second, i_first}),
      .o_payload(payload)
  );

  always_comb begin
    if (!i_rst) begin
      case (i_selected)
        3'b000:  assert (payload == '0);
        3'b001:  assert (payload == i_first);
        3'b010:  assert (payload == i_second);
        3'b100:  assert (payload == i_third);
        default: ;  // Multi-source OR is checked inside the DUT.
      endcase
      cover (i_selected == 0 && &i_first && &i_second && &i_third && payload == 0);
      cover (i_selected == 1 && &i_first && !(|i_second) && !(|i_third) && &payload);
      cover (i_selected == 2 && &i_second && !(|i_first) && !(|i_third) && &payload);
      cover (i_selected == 4 && &i_third && !(|i_first) && !(|i_second) && &payload);
    end
  end
endmodule
